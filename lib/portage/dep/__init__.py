# Copyright 2003-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

"""deps.py -- Portage dependency resolution functions"""

__all__ = [
    "Atom",
    "_build_id_separator",
    "_repo_name_re",
    "_repo_separator",
    "_slot_separator",
    "best_match_to_list",
    "cpvequal",
    "dep_getcpv",
    "dep_getkey",
    "dep_getslot",
    "dep_getusedeps",
    "get_masked_use",
    "get_masked_use_reasons",
    "get_operator",
    "isjustname",
    "isspecific",
    "isvalidatom",
    "match_from_list",
    "match_to_list",
    "paren_enclose",
    "paren_reduce",
    "remove_slot",
    "use_reduce",
    "use_reduce_preserving",
]

import os
import re
import warnings
import weakref
from functools import lru_cache
from typing import TYPE_CHECKING, Optional, Union

import portage.cache.mappings
from portage.eapi import _eapi_attrs, _get_eapi_attrs
from portage.exception import InvalidAtom, InvalidData, InvalidDependString
from portage.localization import _
from portage.versions import (
    _cp,
    _cpv,
    _pkg_str,
    _slot,
    _unknown_repo,
    _vr,
    catpkgsplit,
    cpv_getversion,
    vercmp,
    ververify,
)

try:
    # Not "from . import _parser": pylint reports import-self for that when the
    # extension has not been built, as in the lint-only CI job.
    import portage.dep._parser as _c_dep_parser
except ImportError:
    _c_dep_parser = None

# PORTAGE_NATIVE_DEP_PARSER=0 forces the pure-Python path.  See emerge(1).
if os.environ.get("PORTAGE_NATIVE_DEP_PARSER") == "0":
    _c_dep_parser = None

if TYPE_CHECKING:
    from _emerge.Package import Package


def _c_fill_atom_fields(atom, catom, eapi):
    """Copy the scalar fields of a _parser.Atom onto a portage.dep.Atom.

    Everything except _string, _use and _unevaluated_atom, which the two
    callers set differently.  The C scanner reports the "=*" glob as operator
    "=" with a trailing "*" on the version, so undo that here.
    """
    op = catom.operator
    ver = catom.version
    cpv = catom.cpv
    if op == "=" and ver is not None and ver.endswith("*"):
        op = "=*"
        ver = ver[:-1]
        cpv = cpv[:-1]
    atom._cp = catom.cp
    atom._cpv = cpv
    atom._version = ver
    atom._operator = op
    atom._slot = catom.slot
    atom._sub_slot = catom.sub_slot
    atom._slot_operator = catom.slot_operator
    atom._repo = None
    atom._eapi = eapi
    atom._extended_syntax = False
    atom._build_id = None
    atom._orig_atom = None
    blocker_str = catom.blocker
    atom._blocker_obj = (
        Atom._blocker(forbid_overlap=blocker_str == "!!")
        if blocker_str is not None
        else None
    )


def _c_atom_from_c(catom, eapi, eapi_attrs, uselist, matchall):
    """Construct a portage.dep.Atom from a _parser.Atom, bypassing __init__ regex."""
    a = Atom.__new__(Atom)
    a._string = str(catom)
    _c_fill_atom_fields(a, catom, eapi)
    a._unevaluated_atom = a
    use_tokens = catom.use
    if use_tokens is not None:
        en, dis, miss_en, miss_dis, cond, req = _c_dep_parser.classify_use_deps(
            use_tokens
        )
        a._use = _intern_use_dep(
            _use_dep(
                use_tokens,
                eapi_attrs,
                enabled_flags=en,
                disabled_flags=dis,
                missing_enabled=miss_en,
                missing_disabled=miss_dis,
                conditional=cond,
                required=req,
            )
        )
        if not matchall and a._use.conditional:
            a = a.evaluate_conditionals(uselist)
    else:
        a._use = None
    return _intern_atom(a)


def _c_convert_result(items, eapi, eapi_attrs, uselist, matchall):
    result = []
    for item in items:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, list):
            result.append(_c_convert_result(item, eapi, eapi_attrs, uselist, matchall))
        else:
            result.append(_c_atom_from_c(item, eapi, eapi_attrs, uselist, matchall))
    return result


def _c_normalize_alts(group, empty_always_true):
    """Reduce the alternatives of one || group to use_reduce's non-flat form."""
    alts = []
    i = 0
    n = len(group)
    while i < n:
        item = group[i]
        if isinstance(item, str):  # a nested '||'
            i += 1
            nested = _c_normalize_alts(group[i], empty_always_true)
            if nested:
                alts.extend(nested)
            elif not empty_always_true:
                # empty nested || -> placeholder atom (EAPI 7+)
                alts.append([Atom("__const__/empty-any-of")])
        elif isinstance(item, list):
            # conjunction: normalize under_anyof to suppress bracket removal
            sub = _c_normalize_seq(item, empty_always_true, under_anyof=True)
            if len(sub) == 1:
                # ( X ) alternative -> X
                alts.append(sub[0])
            elif len(sub) == 2 and sub[0] == "||":
                # ( || ( ... ) ) alternative -> its alternatives flatten into
                # the enclosing any-of.
                alts.extend(sub[1])
            elif sub:
                alts.append(sub)
        else:
            alts.append(item)
        i += 1
    return alts


def _c_normalize_seq(seq, empty_always_true, under_anyof=False):
    """Reduce a C parse (sub)tree to use_reduce's non-flat form.

    under_anyof: this sequence is an alternative of an enclosing || group;
    use_reduce keeps redundant brackets there, suppressing conjunction inlining."""
    out = []
    i = 0
    n = len(seq)
    while i < n:
        item = seq[i]
        if isinstance(item, str):  # '||'
            i += 1
            alts = _c_normalize_alts(seq[i], empty_always_true)
            if not alts:
                # || ( ) -> dropped (EAPI < 7) or a const placeholder (EAPI 7+).
                if not empty_always_true:
                    out.append(Atom("__const__/empty-any-of"))
            elif len(alts) == 1:
                # || ( X ) -> X
                alt = alts[0]
                if isinstance(alt, list) and not under_anyof:
                    out.extend(alt)
                else:
                    out.append(alt)
            else:
                out.append("||")
                out.append(alts)
        elif isinstance(item, list):
            out.extend(
                _c_normalize_seq(item, empty_always_true, under_anyof=under_anyof)
            )
        else:
            out.append(item)
        i += 1
    return out


def _c_flatten_result(items, out, eapi, eapi_attrs, uselist, matchall):
    """Recursively flatten the C parse tree into use_reduce(flat=True) form.
    Nested || groups produce repeated '||' tokens, matching the Python path."""
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, list):
            _c_flatten_result(item, out, eapi, eapi_attrs, uselist, matchall)
        else:
            out.append(_c_atom_from_c(item, eapi, eapi_attrs, uselist, matchall))
    return out


def _c_fast_use_reduce(depstr, uselist, matchall, eapi, flat):
    raw = _c_dep_parser.parse(depstr, uselist=uselist, matchall=matchall)
    eapi_attrs = _get_eapi_attrs(eapi)
    if flat:
        return _c_flatten_result(raw, [], eapi, eapi_attrs, uselist, matchall)
    result = _c_convert_result(raw, eapi, eapi_attrs, uselist, matchall)
    return _c_normalize_seq(result, eapi_attrs.empty_groups_always_true)


# \w is [a-zA-Z0-9_]

# PMS 3.1.3: A slot name may contain any of the characters [A-Za-z0-9+_.-].
# It must not begin with a hyphen or a dot.
_slot_separator = ":"
# loosely match SLOT, which may have an optional ABI part
_slot_loose = r"([\w+./*=-]+)"

_use = r"\[.*\]"
_op = r"([=~]|[><]=?)"

_repo_separator = "::"
_repo_name = r"[\w][\w-]*"
_repo_name_re = re.compile(rf"^{_repo_name}\Z", re.ASCII)

_extended_cat = r"[\w+*][\w+.*-]*"

_slot_dep_re_cache = {}

_build_id_separator = "-"


def _get_slot_dep_re(eapi_attrs: _eapi_attrs) -> re.Pattern:
    cache_key = eapi_attrs.slot_operator
    slot_re = _slot_dep_re_cache.get(cache_key)
    if slot_re is not None:
        return slot_re

    if eapi_attrs.slot_operator:
        slot_re = (
            "("
            # we don't want to name this group "slot",
            # as that group name is already used in _get_atom_re()
            + f"(?P<main_slot>{_slot})"
            + ("(/" + f"(?P<sub_slot>{_slot})" + ")?")
            + ")?"
        ) + "(?P<slot_operator>[*=])?"
    else:
        slot_re = _slot

    slot_re = re.compile(rf"^{slot_re}\Z", re.VERBOSE | re.ASCII)

    _slot_dep_re_cache[cache_key] = slot_re
    return slot_re


def _match_slot(atom: "Atom", pkg: "Package") -> bool:
    if pkg.slot == atom.slot:
        if not atom.sub_slot:
            return True
        if atom.sub_slot == pkg.sub_slot:
            return True
    return False


_atom_re = None


def _get_atom_re(eapi_attrs: portage.eapi._eapi_attrs) -> re.Pattern:
    global _atom_re
    if _atom_re is not None:
        return _atom_re

    cp_re = _cp
    cpv_re = _cpv

    _atom_re = re.compile(
        rf"""
        ^
        (?P<without_use>
            (?:
                (?P<op>{_op}{cpv_re})
                |
                (?P<star>={cpv_re}\*)
                |
                (?P<simple>{cp_re})
            )
            (?:
                {_slot_separator}
                (?P<slot>{_slot_loose})
            )?
            (?:
                {_repo_separator}
                (?P<repo>{_repo_name})
            )?
        )
        (?P<usedeps>{_use})?
        \Z
        """,
        re.VERBOSE | re.ASCII,
    )
    return _atom_re


_atom_wildcard_re = None


def _get_atom_wildcard_re(eapi_attrs):
    global _atom_wildcard_re
    if _atom_wildcard_re is not None:
        return _atom_wildcard_re

    pkg_re = r"[\w+*][\w+*-]*?"

    _atom_wildcard_re = re.compile(
        rf"""
        ^
        (?:
            (?P<simple>
                {_extended_cat}
                /
                {pkg_re}
                (?:
                    -{_vr}
                )?
            )
            |
            (?P<star>=
                {_extended_cat}
                /
                {pkg_re}
                -
                (?P<version>\*\w+\*)
            )
        )
        (?:
            {_slot_separator}
            (?P<slot>{_slot_loose})
        )?
        (?:
            {_repo_separator}
            (?P<repo>{_repo_name})
        )?
        \Z
        """,
        re.VERBOSE | re.ASCII,
    )
    return _atom_wildcard_re


_usedep_re = None


def _get_usedep_re(eapi_attrs):
    """
    @param eapi_attrs: The EAPI attributes from _get_eapi_attrs
    @type eapi_attrs: _eapi_attrs
    @rtype: regular expression object
    @return: A regular expression object that matches valid USE deps for the
            given eapi.
    """
    global _usedep_re
    if _usedep_re is not None:
        return _usedep_re

    _usedep_re = re.compile(
        r"^(?P<prefix>[!-]?)(?P<flag>"
        + r"[A-Za-z0-9][A-Za-z0-9+_@-]*"
        + r")(?P<default>(\(\+\)|\(\-\))?)(?P<suffix>[?=]?)$"
    )
    return _usedep_re


_useflag_re = None


def _get_useflag_re(eapi):
    """
    When eapi is None then validation is not as strict, since we want the
    same to work for multiple EAPIs that may have slightly different rules.
    @param eapi: The EAPI
    @type eapi: String or None
    @rtype: regular expression object
    @return: A regular expression object that matches valid USE flags for the
            given eapi.
    """
    global _useflag_re
    if _useflag_re is not None:
        return _useflag_re

    _useflag_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+_@-]*$")
    return _useflag_re


def cpvequal(cpv1: Union[str, _pkg_str], cpv2: Union[str, _pkg_str]) -> bool:
    """
    Example Usage:
            >>> from portage.dep import cpvequal
            >>> cpvequal("sys-apps/portage-2.1","sys-apps/portage-2.1")
            >>> True

    @param cpv1: CategoryPackageVersion (no operators) Example: "sys-apps/portage-2.1"
    @param cpv2: CategoryPackageVersion (no operators) Example: "sys-apps/portage-2.1"
    @return:
            1.  True if cpv1 = cpv2
            2.  False Otherwise
            3.  Throws PortageException if cpv1 or cpv2 is not a CPV
    """

    try:
        try:
            split1 = cpv1.cpv_split
        except AttributeError:
            cpv1 = _pkg_str(cpv1)
            split1 = cpv1.cpv_split

        try:
            split2 = cpv2.cpv_split
        except AttributeError:
            cpv2 = _pkg_str(cpv2)
            split2 = cpv2.cpv_split

    except InvalidData:
        raise portage.exception.PortageException(
            _("Invalid data '%s, %s', parameter was not a CPV") % (cpv1, cpv2)
        )

    if split1[0] != split2[0] or split1[1] != split2[1]:
        return False

    return vercmp(cpv1.version, cpv2.version) == 0


def paren_reduce(mystr, _deprecation_warn=True):
    """
    Take a string and convert all paren enclosed entities into sublists and
    split the list elements by spaces. All redundant brackets are removed.

    Example usage:
            >>> paren_reduce('foobar foo? ( bar baz )')
            ['foobar', 'foo?', ['bar', 'baz']]

    @param mystr: The string to reduce
    @type mystr: String
    @rtype: Array
    @return: The reduced string in an array
    """
    if portage._internal_caller and _deprecation_warn:
        warnings.warn(
            _("%s is deprecated and will be removed without replacement.")
            % ("portage.dep.paren_reduce",),
            DeprecationWarning,
            stacklevel=2,
        )
    mysplit = mystr.split()
    level = 0
    stack = [[]]
    need_bracket = False

    for token in mysplit:
        if token == "(":
            need_bracket = False
            stack.append([])
            level += 1
        elif token == ")":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
            if level > 0:
                level -= 1
                l = stack.pop()
                is_single = len(l) == 1 or (
                    len(l) == 2 and (l[0] == "||" or l[0][-1] == "?")
                )

                def ends_in_any_of_dep(k):
                    return k >= 0 and stack[k] and stack[k][-1] == "||"

                def ends_in_operator(k):
                    return (
                        k >= 0
                        and stack[k]
                        and (stack[k][-1] == "||" or stack[k][-1][-1] == "?")
                    )

                def special_append():
                    """
                    Use extend instead of append if possible. This kills all redundant brackets.
                    """
                    if is_single and (
                        not stack[level] or not stack[level][-1][-1] == "?"
                    ):
                        if len(l) == 1 and isinstance(l[0], list):
                            # l = [[...]]
                            stack[level].extend(l[0])
                        else:
                            stack[level].extend(l)
                    else:
                        stack[level].append(l)

                if l:
                    if not ends_in_any_of_dep(level - 1) and not ends_in_operator(
                        level
                    ):
                        # Optimize: ( ( ... ) ) -> ( ... ). Make sure there is no '||' hanging around.
                        stack[level].extend(l)
                    elif not stack[level]:
                        # An '||' in the level above forces us to keep to brackets.
                        special_append()
                    elif len(l) == 1 and ends_in_any_of_dep(level):
                        # Optimize: || ( A ) -> A
                        stack[level].pop()
                        special_append()
                    elif (
                        len(l) == 2
                        and (l[0] == "||" or l[0][-1] == "?")
                        and stack[level][-1] in (l[0], "||")
                    ):
                        # Optimize: 	|| ( || ( ... ) ) -> || ( ... )
                        # 			foo? ( foo? ( ... ) ) -> foo? ( ... )
                        # 			|| ( foo? ( ... ) ) -> foo? ( ... )
                        stack[level].pop()
                        special_append()
                    else:
                        special_append()
                else:
                    if stack[level] and (
                        stack[level][-1] == "||" or stack[level][-1][-1] == "?"
                    ):
                        stack[level].pop()
            else:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
        elif token == "||":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
            need_bracket = True
            stack[level].append(token)
        else:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)

            if token[-1] == "?":
                need_bracket = True

            stack[level].append(token)

    if level != 0 or need_bracket:
        raise InvalidDependString(_("malformed syntax: '%s'") % mystr)

    return stack[0]


_ParenEncloseType = list[Union[str, "Atom", "_ParenEncloseType"]]


def paren_enclose(
    mylist: _ParenEncloseType, unevaluated_atom: bool = False, opconvert: bool = False
) -> str:
    """
    Convert a list to a string with sublists enclosed with parens.

    @param mylist: The list
    @return: The paren enclosed string

    Example usage:
            >>> test = ['foobar','foo',['bar','baz']]
            >>> paren_enclose(test)
            'foobar foo ( bar baz )'
    """
    mystrparts = []
    for x in mylist:
        if isinstance(x, list):
            if opconvert and x and x[0] == "||":
                mystrparts.append(f"{x[0]} ( {paren_enclose(x[1:])} )")
            else:
                mystrparts.append(f"( {paren_enclose(x)} )")
        else:
            if unevaluated_atom and isinstance(x, Atom):
                x = x.unevaluated_atom
            mystrparts.append(str(x))
    return " ".join(mystrparts)


@lru_cache(1024)
def _use_reduce_cached(
    depstr: str,
    uselist,
    masklist,
    matchall: bool,
    excludeall,
    is_src_uri: bool,
    eapi: Optional[str],
    opconvert: bool,
    flat: bool,
    is_valid_flag,
    token_class,
    matchnone: bool,
    subset,
):
    if opconvert and flat:
        raise ValueError(
            "portage.dep.use_reduce: 'opconvert' and 'flat' are mutually exclusive"
        )

    if matchall and matchnone:
        raise ValueError(
            "portage.dep.use_reduce: 'matchall' and 'matchnone' are mutually exclusive"
        )

    eapi_attrs = _get_eapi_attrs(eapi)
    useflag_re = _get_useflag_re(eapi)

    def is_active(conditional: str):
        """
        Decides if a given use conditional is active.
        """
        if conditional.startswith("!"):
            flag = conditional[1:-1]
            is_negated = True
        else:
            flag = conditional[:-1]
            is_negated = False

        if is_valid_flag:
            if not is_valid_flag(flag):
                msg = f"USE flag '{flag}' referenced in conditional '{conditional}' is not in IUSE"
                e = InvalidData(msg, category="IUSE.missing")
                raise InvalidDependString(msg, errors=(e,))
        else:
            if useflag_re.match(flag) is None:
                raise InvalidDependString(
                    f"invalid use flag '{flag}' in conditional '{conditional}'"
                )

        if is_negated and flag in excludeall:
            return False

        if flag in masklist:
            return is_negated

        if matchall:
            return True

        if matchnone:
            return False

        return (flag in uselist and not is_negated) or (
            flag not in uselist and is_negated
        )

    if subset:

        def select_subset(dep_struct, disjunction, selected):
            result = []
            stack = list(dep_struct)
            stack.reverse()
            while stack:
                token = stack.pop()
                try:
                    conditional = token.endswith("?")
                except AttributeError:
                    if disjunction:
                        children = select_subset(token, False, selected)
                        if children:
                            result.append(children)
                    else:
                        result.extend(select_subset(token, False, selected))
                else:
                    if conditional:
                        children = stack.pop()
                        if is_active(token):
                            if disjunction:
                                children = select_subset(
                                    children, False, selected or token[:-1] in subset
                                )
                                if children:
                                    result.append(children)
                            else:
                                result.extend(
                                    select_subset(
                                        children,
                                        False,
                                        selected or token[:-1] in subset,
                                    )
                                )
                    elif token == "||":
                        children = select_subset(stack.pop(), True, selected)
                        if children:
                            if disjunction:
                                result.extend(children)
                            else:
                                result.append(token)
                                result.append(children)
                    elif selected:
                        result.append(token)
            return result

        depstr = paren_enclose(
            select_subset(paren_reduce(depstr, _deprecation_warn=False), False, False)
        )

    def missing_white_space_check(token, pos):
        """
        Used to generate good error messages for invalid tokens.
        """
        for x in (")", "(", "||"):
            if token.startswith(x) or token.endswith(x):
                raise InvalidDependString(
                    _("missing whitespace around '%s' at '%s', token %s")
                    % (x, token, pos + 1)
                )

    mysplit = depstr.split()
    # Count the bracket level.
    level = 0
    # We parse into a stack. Every time we hit a '(', a new empty list is appended to the stack.
    # When we hit a ')', the last list in the stack is merged with list one level up.
    stack = [[]]
    # Set need_bracket to True after use conditionals or ||. Other tokens need to ensure
    # that need_bracket is not True.
    need_bracket = False
    # Set need_simple_token to True after a SRC_URI arrow. Other tokens need to ensure
    # that need_simple_token is not True.
    need_simple_token = False

    for pos, token in enumerate(mysplit):
        if token == "(":
            if need_simple_token:
                raise InvalidDependString(
                    _("expected: file name, got: '%s', token %s") % (token, pos + 1)
                )
            if len(mysplit) >= pos + 2 and mysplit[pos + 1] == ")":
                raise InvalidDependString(
                    _("expected: dependency string, got: ')', token %s") % (pos + 1,)
                )
            need_bracket = False
            stack.append([])
            level += 1
        elif token == ")":
            if need_bracket:
                raise InvalidDependString(
                    _("expected: '(', got: '%s', token %s") % (token, pos + 1)
                )
            if need_simple_token:
                raise InvalidDependString(
                    _("expected: file name, got: '%s', token %s") % (token, pos + 1)
                )
            if level > 0:
                level -= 1
                l = stack.pop()

                is_single = (
                    len(l) == 1
                    or (opconvert and l and l[0] == "||")
                    or (not opconvert and len(l) == 2 and l[0] == "||")
                )
                ignore = False

                if flat:
                    # In 'flat' mode, we simply merge all lists into a single large one.
                    if (
                        stack[level]
                        and isinstance(stack[level][-1], str)
                        and stack[level][-1][-1] == "?"
                    ):
                        # The last token before the '(' that matches the current ')'
                        # was a use conditional. The conditional is removed in any case.
                        # Merge the current list if needed.
                        if is_active(stack[level][-1]):
                            stack[level].pop()
                            stack[level].extend(l)
                        else:
                            stack[level].pop()
                    else:
                        stack[level].extend(l)
                    continue

                if stack[level] and isinstance(stack[level][-1], str):
                    if stack[level][-1] == "||" and not l:
                        # Optimize: || ( ) -> .
                        if not eapi_attrs.empty_groups_always_true:
                            # in EAPI 7+, we need to fail here
                            l.append((token_class or str)("__const__/empty-any-of"))
                        stack[level].pop()
                    elif stack[level][-1][-1] == "?":
                        # The last token before the '(' that matches the current ')'
                        # was a use conditional, remove it and decide if we
                        # have to keep the current list.
                        if not is_active(stack[level][-1]):
                            ignore = True
                        stack[level].pop()

                def ends_in_any_of_dep(k):
                    return k >= 0 and stack[k] and stack[k][-1] == "||"

                def starts_with_any_of_dep(k):
                    # 'ends_in_any_of_dep' for opconvert
                    return k >= 0 and stack[k] and stack[k][0] == "||"

                def last_any_of_operator_level(k):
                    # Returns the level of the last || operator if it is in effect for
                    # the current level. It is not in effect, if there is a level, that
                    # ends in a non-operator. This is almost equivalent to stack[level][-1]=="||",
                    # expect that it skips empty levels.
                    while k >= 0:
                        if stack[k] and isinstance(stack[k][-1], str):
                            if stack[k][-1] == "||":
                                return k
                            if stack[k][-1][-1] != "?":
                                return -1
                        k -= 1
                    return -1

                def special_append():
                    """
                    Use extend instead of append if possible. This kills all redundant brackets.
                    """
                    if is_single:
                        # Either [A], [[...]] or [|| [...]]
                        if l[0] == "||" and ends_in_any_of_dep(level - 1):
                            if opconvert:
                                stack[level].extend(l[1:])
                            else:
                                stack[level].extend(l[1])
                        elif len(l) == 1 and isinstance(l[0], list):
                            # l = [[...]]
                            last = last_any_of_operator_level(level - 1)
                            if last == -1:
                                if (
                                    opconvert
                                    and isinstance(l[0], list)
                                    and l[0]
                                    and l[0][0] == "||"
                                ):
                                    stack[level].append(l[0])
                                else:
                                    stack[level].extend(l[0])
                            else:
                                if opconvert and l[0] and l[0][0] == "||":
                                    stack[level].extend(l[0][1:])
                                else:
                                    stack[level].append(l[0])
                        else:
                            stack[level].extend(l)
                    else:
                        if opconvert and stack[level] and stack[level][-1] == "||":
                            stack[level][-1] = ["||"] + l
                        else:
                            stack[level].append(l)

                if l and not ignore:
                    # The current list is not empty and we don't want to ignore it because
                    # of an inactive use conditional.
                    if not ends_in_any_of_dep(level - 1) and not ends_in_any_of_dep(
                        level
                    ):
                        # Optimize: ( ( ... ) ) -> ( ... ). Make sure there is no '||' hanging around.
                        stack[level].extend(l)
                    elif not stack[level]:
                        # An '||' in the level above forces us to keep to brackets.
                        special_append()
                    elif is_single and ends_in_any_of_dep(level):
                        # Optimize: || ( A ) -> A,  || ( || ( ... ) ) -> || ( ... )
                        stack[level].pop()
                        special_append()
                    elif ends_in_any_of_dep(level) and ends_in_any_of_dep(level - 1):
                        # Optimize: || ( A || ( B C ) ) -> || ( A B C )
                        stack[level].pop()
                        stack[level].extend(l)
                    else:
                        if opconvert and ends_in_any_of_dep(level):
                            # In opconvert mode, we have to move the operator from the level
                            # above into the current list.
                            stack[level].pop()
                            stack[level].append(["||"] + l)
                        else:
                            special_append()

            else:
                raise InvalidDependString(
                    _("no matching '%s' for '%s', token %s") % ("(", ")", pos + 1)
                )
        elif token == "||":
            if is_src_uri:
                raise InvalidDependString(
                    _("any-of dependencies are not allowed in SRC_URI: token %s")
                    % (pos + 1,)
                )
            if need_bracket:
                raise InvalidDependString(
                    _("expected: '(', got: '%s', token %s") % (token, pos + 1)
                )
            need_bracket = True
            stack[level].append(token)
        elif token == "->":
            if need_simple_token:
                raise InvalidDependString(
                    _("expected: file name, got: '%s', token %s") % (token, pos + 1)
                )
            if not is_src_uri:
                raise InvalidDependString(
                    _("SRC_URI arrow are only allowed in SRC_URI: token %s")
                    % (pos + 1,)
                )
            if not eapi_attrs.src_uri_arrows:
                raise InvalidDependString(
                    _("SRC_URI arrow not allowed in EAPI %s: token %s")
                    % (eapi, pos + 1)
                )
            need_simple_token = True
            stack[level].append(token)
        else:
            if need_bracket:
                raise InvalidDependString(
                    _("expected: '(', got: '%s', token %s") % (token, pos + 1)
                )

            if need_simple_token and "/" in token:
                # The last token was a SRC_URI arrow, make sure we have a simple file name.
                raise InvalidDependString(
                    _("expected: file name, got: '%s', token %s") % (token, pos + 1)
                )

            if token[-1] == "?":
                need_bracket = True
            else:
                need_simple_token = False
                if is_src_uri:
                    if (
                        not eapi_attrs.selective_src_uri_restriction
                        and token.startswith(("fetch+", "mirror+"))
                    ):
                        raise InvalidDependString(
                            _(
                                "Selective fetch/mirror restriction not allowed "
                                "in EAPI %s: token %s"
                            )
                            % (eapi, pos + 1)
                        )
                elif token_class:
                    # Add a hack for SRC_URI here, to avoid conditional code at the consumer level
                    try:
                        token = token_class(
                            token, eapi=eapi, is_valid_flag=is_valid_flag
                        )
                    except InvalidAtom as e:
                        missing_white_space_check(token, pos)
                        raise InvalidDependString(
                            _("Invalid atom (%s), token %s") % (e, pos + 1), errors=(e,)
                        )
                    except SystemExit:
                        raise
                    except Exception:
                        missing_white_space_check(token, pos)
                        raise InvalidDependString(
                            _("Invalid token '%s', token %s") % (token, pos + 1)
                        )

                    if not matchall and hasattr(token, "evaluate_conditionals"):
                        token = token.evaluate_conditionals(uselist)

                    if type(token) is Atom:
                        # The is_valid_flag check above is the only part of
                        # construction which is not a pure function of the
                        # constructor arguments, so interning has to happen
                        # here rather than in Atom.__new__.
                        token = _intern_atom(token)

            stack[level].append(token)

    if level != 0:
        raise InvalidDependString(_("Missing '%s' at end of string") % (")",))

    if need_bracket:
        raise InvalidDependString(_("Missing '%s' at end of string") % ("(",))

    if need_simple_token:
        raise InvalidDependString(_("Missing file name at end of string"))

    return stack[0]


def use_reduce(
    depstr: str,
    uselist=(),
    masklist=(),
    matchall: bool = False,
    excludeall=(),
    is_src_uri: bool = False,
    eapi: Optional[str] = None,
    opconvert: bool = False,
    flat: bool = False,
    is_valid_flag=None,
    token_class=None,
    matchnone: bool = False,
    subset=None,
):
    """
    Takes a dep string and reduces the use? conditionals out, leaving an array
    with subarrays. All redundant brackets are removed.

    @param depstr: depstring
    @type depstr: String
    @param uselist: Sequence of use enabled flags
    @type uselist: Sequence
    @param masklist: Sequence of masked flags (always treated as disabled)
    @type masklist: Sequence
    @param matchall: Treat all conditionals as active. Used by repoman.
    @type matchall: Bool
    @param excludeall: Sequence of flags for which negated conditionals are always treated as inactive.
    @type excludeall: Sequence
    @param is_src_uri: Indicates if depstr represents a SRC_URI
    @type is_src_uri: Bool
    @param eapi: Indicates the EAPI the dep string has to comply to
    @type eapi: String
    @param opconvert: Put every operator as first element into it's argument list
    @type opconvert: Bool
    @param flat: Create a flat list of all tokens
    @type flat: Bool
    @param is_valid_flag: Function that decides if a given use flag might be used in use conditionals
    @type is_valid_flag: Function
    @param token_class: Convert all non operator tokens into this class
    @type token_class: Class
    @param matchnone: Treat all conditionals as inactive. Used by digestgen().
    @type matchnone: Bool
    @param subset: Select a subset of dependencies conditional on the given flags
    @type subset: Sequence
    @rtype: List
    @return: The use reduced depend array
    """
    if isinstance(depstr, list):
        if portage._internal_caller:
            warnings.warn(
                _(
                    "Passing paren_reduced dep arrays to %s is deprecated. "
                    + "Pass the original dep string instead."
                )
                % ("portage.dep.use_reduce",),
                DeprecationWarning,
                stacklevel=2,
            )
        depstr = paren_enclose(depstr)

    if uselist is not None:
        uselist = frozenset(uselist)
    if masklist is not None:
        masklist = frozenset(masklist)
    if excludeall is not None:
        excludeall = frozenset(excludeall)
    if subset is not None:
        subset = frozenset(subset)

    if (
        _c_dep_parser is not None
        # The fast path builds portage.dep.Atom directly, so it cannot serve
        # a caller that asked for some other token class.
        and token_class is Atom
        and not is_src_uri
        and not opconvert
        and is_valid_flag is None
        and subset is None
        and not matchnone
        and not masklist
        and not excludeall
        # C grammar is EAPI 5+ only; eapi=None is permissive.
        and (eapi is None or _get_eapi_attrs(eapi).slot_operator)
    ):
        try:
            return _c_fast_use_reduce(depstr, uselist, matchall, eapi, flat)
        except ValueError as e:
            raise InvalidDependString(str(e)) from e

    result = _use_reduce_cached(
        depstr,
        uselist,
        masklist,
        matchall,
        excludeall,
        is_src_uri,
        eapi,
        opconvert,
        flat,
        is_valid_flag,
        token_class,
        matchnone,
        subset,
    )

    # The list returned by this function may be modified, so return a copy.
    return result[:]


# The dependency keys that may contain conditionals on runtime-switchable
# USE flags (IUSE_RUNTIME, GLEP 62).
_iuse_runtime_dep_keys = ("PDEPEND", "RDEPEND")


def use_reduce_preserving(
    depstr: str,
    uselist=(),
    preserve=(),
    eapi: Optional[str] = None,
    token_class=None,
):
    """
    Like use_reduce(), but leave USE conditionals on the flags in
    preserve unevaluated, so that the result can be reduced again later
    once their final values are known.

    Atoms whose USE dependencies are conditional on preserved flags are
    expanded into equivalent USE conditional groups, since there is no
    way to evaluate only part of an atom's conditionals.

    The result is a list in the format accepted by paren_enclose(),
    where each preserved conditional is a "flag?" or "!flag?" string
    followed by a list.

    @param depstr: depstring
    @type depstr: String
    @param uselist: Sequence of use enabled flags
    @type uselist: Sequence
    @param preserve: Flags whose conditionals are left unevaluated
    @type preserve: Sequence
    @param eapi: Indicates the EAPI the dep string has to comply to
    @type eapi: String
    @param token_class: Convert all non operator tokens into this class
    @type token_class: Class
    @rtype: List
    @return: The partially use reduced depend array
    """
    uselist = frozenset(uselist)
    preserve = frozenset(preserve)
    if not preserve:
        return use_reduce(depstr, uselist=uselist, eapi=eapi, token_class=token_class)

    # Validate the syntax up front, so that the walk below can assume
    # balanced parentheses and well-formed operators.
    use_reduce(depstr, matchall=True, eapi=eapi, token_class=token_class)

    tokens = depstr.split()

    def expand_atom(atom, flags, use):
        if not flags:
            return [atom.evaluate_conditionals(use)]
        flag = flags[0]
        enabled = expand_atom(atom, flags[1:], use | {flag})
        disabled = expand_atom(atom, flags[1:], use - {flag})
        if enabled == disabled:
            return enabled
        return [f"{flag}?", enabled, f"!{flag}?", disabled]

    def convert(token):
        if token_class is None:
            return [token]
        token = token_class(token, eapi=eapi)
        flags = set()
        if token.use is not None and token.use.conditional is not None:
            for v in token.use.conditional.values():
                flags.update(v)
        return expand_atom(token, sorted(preserve.intersection(flags)), uselist)

    def append_group(out, group, in_any):
        # Add an all-of group to out. Outside of an any-of group, its
        # elements are part of the enclosing all-of group. Inside
        # one, it is a single choice: a list, unless it has only one
        # element.
        if not group:
            return
        if not in_any:
            out.extend(group)
        elif len(group) == 1:
            out.append(group[0])
        else:
            out.append(group)

    def walk(i, in_any):
        # Reduce tokens from index i up to the ")" that closes the current
        # group, or to the end. in_any says whether the current group is an
        # any-of group. Returns the reduced group and the index after it.
        out = []
        while i < len(tokens):
            token = tokens[i]
            if token == ")":
                return out, i + 1
            if token in ("||", "^^", "??"):
                # i + 1 is the "(" that opens the group.
                group, i = walk(i + 2, True)
                if group:
                    out.append(token)
                    out.append(group)
            elif token == "(":
                group, i = walk(i + 1, False)
                append_group(out, group, in_any)
            elif token[-1] == "?":
                negated = token[0] == "!"
                flag = token[1:-1] if negated else token[:-1]
                group, i = walk(i + 2, False)
                if flag in preserve:
                    # Keep the conditional for a later use_reduce().
                    if group:
                        out.append(token)
                        out.append(group)
                elif (flag in uselist) != negated:
                    # The condition holds, so the group behaves like a
                    # plain parenthesized group.
                    append_group(out, group, in_any)
            else:
                # An atom, which may expand into conditional groups.
                append_group(out, convert(token), in_any)
                i += 1
        return out, i

    return walk(0, False)[0]


class _use_dep:
    __slots__ = (
        "__weakref__",
        "_eapi_attrs",
        "conditional",
        "disabled",
        "enabled",
        "missing_disabled",
        "missing_enabled",
        "required",
        "tokens",
    )

    class _conditionals_class:
        __slots__ = ("disabled", "enabled", "equal", "not_equal")

        def items(self):
            for k in self.__slots__:
                v = getattr(self, k, None)
                if v:
                    yield (k, v)

        def values(self):
            for k in self.__slots__:
                v = getattr(self, k, None)
                if v:
                    yield v

    # used in InvalidAtom messages
    _conditional_strings = {
        "enabled": "%s?",
        "disabled": "!%s?",
        "equal": "%s=",
        "not_equal": "!%s=",
    }

    def __init__(
        self,
        use,
        eapi_attrs,
        enabled_flags=None,
        disabled_flags=None,
        missing_enabled=None,
        missing_disabled=None,
        conditional=None,
        required=None,
    ):
        self._eapi_attrs = eapi_attrs

        if enabled_flags is not None:
            # A shortcut for the classe's own methods.
            self.tokens = use
            if not isinstance(self.tokens, tuple):
                self.tokens = tuple(self.tokens)

            self.required = frozenset(required)
            self.enabled = frozenset(enabled_flags)
            self.disabled = frozenset(disabled_flags)
            self.missing_enabled = frozenset(missing_enabled)
            self.missing_disabled = frozenset(missing_disabled)
            self.conditional = None

            if conditional:
                self.conditional = self._conditionals_class()
                for k in "enabled", "disabled", "equal", "not_equal":
                    setattr(self.conditional, k, frozenset(conditional.get(k, [])))

            return

        enabled_flags = set()
        disabled_flags = set()
        missing_enabled = set()
        missing_disabled = set()
        no_default = set()

        conditional = {}
        usedep_re = _get_usedep_re(self._eapi_attrs)

        for x in use:
            m = usedep_re.match(x)
            if m is None:
                raise InvalidAtom(_("Invalid use dep: '%s'") % (x,))

            operator = m.group("prefix") + m.group("suffix")
            flag = m.group("flag")
            default = m.group("default")

            if not operator:
                enabled_flags.add(flag)
            elif operator == "-":
                disabled_flags.add(flag)
            elif operator == "?":
                conditional.setdefault("enabled", set()).add(flag)
            elif operator == "=":
                conditional.setdefault("equal", set()).add(flag)
            elif operator == "!=":
                conditional.setdefault("not_equal", set()).add(flag)
            elif operator == "!?":
                conditional.setdefault("disabled", set()).add(flag)
            else:
                raise InvalidAtom(_("Invalid use dep: '%s'") % (x,))

            if default:
                if default == "(+)":
                    if flag in missing_disabled or flag in no_default:
                        raise InvalidAtom(_("Invalid use dep: '%s'") % (x,))
                    missing_enabled.add(flag)
                else:
                    if flag in missing_enabled or flag in no_default:
                        raise InvalidAtom(_("Invalid use dep: '%s'") % (x,))
                    missing_disabled.add(flag)
            else:
                if flag in missing_enabled or flag in missing_disabled:
                    raise InvalidAtom(_("Invalid use dep: '%s'") % (x,))
                no_default.add(flag)

        self.tokens = use
        if not isinstance(self.tokens, tuple):
            self.tokens = tuple(self.tokens)

        self.required = frozenset(no_default)

        self.enabled = frozenset(enabled_flags)
        self.disabled = frozenset(disabled_flags)
        self.missing_enabled = frozenset(missing_enabled)
        self.missing_disabled = frozenset(missing_disabled)
        self.conditional = None

        if conditional:
            self.conditional = self._conditionals_class()
            for k in "enabled", "disabled", "equal", "not_equal":
                setattr(self.conditional, k, frozenset(conditional.get(k, ())))

    def __bool__(self):
        return bool(self.tokens)

    def __str__(self):
        if not self.tokens:
            return ""
        return f"[{','.join(self.tokens)}]"

    def __repr__(self):
        return f"portage.dep._use_dep({self.tokens!r})"

    def evaluate_conditionals(self, use):
        """
        Create a new instance with conditionals evaluated.

        Conditional evaluation behavior:

                parent state   conditional   result

                 x              x?            x
                -x              x?
                 x             !x?
                -x             !x?           -x

                 x              x=            x
                -x              x=           -x
                 x             !x=           -x
                -x             !x=            x

        Conditional syntax examples:

                Compact Form        Equivalent Expanded Form

                foo[bar?]           bar? ( foo[bar]  ) !bar? ( foo       )
                foo[!bar?]          bar? ( foo       ) !bar? ( foo[-bar] )
                foo[bar=]           bar? ( foo[bar]  ) !bar? ( foo[-bar] )
                foo[!bar=]          bar? ( foo[-bar] ) !bar? ( foo[bar]  )

        """
        enabled_flags = set(self.enabled)
        disabled_flags = set(self.disabled)

        tokens = []
        usedep_re = _get_usedep_re(self._eapi_attrs)

        for x in self.tokens:
            m = usedep_re.match(x)

            operator = m.group("prefix") + m.group("suffix")
            flag = m.group("flag")
            default = m.group("default")
            if default is None:
                default = ""

            if operator == "?":
                if flag in use:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
            elif operator == "=":
                if flag in use:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
                else:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
            elif operator == "!=":
                if flag in use:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
                else:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
            elif operator == "!?":
                if flag not in use:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
            else:
                tokens.append(x)

        return _intern_use_dep(
            _use_dep(
                tokens,
                self._eapi_attrs,
                enabled_flags=enabled_flags,
                disabled_flags=disabled_flags,
                missing_enabled=self.missing_enabled,
                missing_disabled=self.missing_disabled,
                required=self.required,
            )
        )

    def violated_conditionals(self, other_use, is_valid_flag, parent_use=None):
        """
        Create a new instance with satisfied use deps removed.
        """
        if parent_use is None and self.conditional:
            raise InvalidAtom(
                "violated_conditionals needs 'parent_use'"
                + " parameter for conditional flags."
            )

        enabled_flags = set()
        disabled_flags = set()

        conditional = {}
        tokens = []

        all_defaults = self.missing_enabled | self.missing_disabled

        def validate_flag(flag):
            return is_valid_flag(flag) or flag in all_defaults

        usedep_re = _get_usedep_re(self._eapi_attrs)

        for x in self.tokens:
            m = usedep_re.match(x)

            operator = m.group("prefix") + m.group("suffix")
            flag = m.group("flag")

            if not validate_flag(flag):
                tokens.append(x)
                if not operator:
                    enabled_flags.add(flag)
                elif operator == "-":
                    disabled_flags.add(flag)
                elif operator == "?":
                    conditional.setdefault("enabled", set()).add(flag)
                elif operator == "=":
                    conditional.setdefault("equal", set()).add(flag)
                elif operator == "!=":
                    conditional.setdefault("not_equal", set()).add(flag)
                elif operator == "!?":
                    conditional.setdefault("disabled", set()).add(flag)

                continue

            if not operator:
                if flag not in other_use:
                    if is_valid_flag(flag) or flag in self.missing_disabled:
                        tokens.append(x)
                        enabled_flags.add(flag)
            elif operator == "-":
                if flag not in other_use:
                    if not is_valid_flag(flag):
                        if flag in self.missing_enabled:
                            tokens.append(x)
                            disabled_flags.add(flag)
                else:
                    tokens.append(x)
                    disabled_flags.add(flag)
            elif operator == "?":
                if flag not in parent_use or flag in other_use:
                    continue

                if is_valid_flag(flag) or flag in self.missing_disabled:
                    tokens.append(x)
                    conditional.setdefault("enabled", set()).add(flag)
            elif operator == "=":
                if flag in parent_use and flag not in other_use:
                    if is_valid_flag(flag):
                        tokens.append(x)
                        conditional.setdefault("equal", set()).add(flag)
                    else:
                        if flag in self.missing_disabled:
                            tokens.append(x)
                            conditional.setdefault("equal", set()).add(flag)
                elif flag not in parent_use:
                    if flag not in other_use:
                        if not is_valid_flag(flag):
                            if flag in self.missing_enabled:
                                tokens.append(x)
                                conditional.setdefault("equal", set()).add(flag)
                    else:
                        tokens.append(x)
                        conditional.setdefault("equal", set()).add(flag)
            elif operator == "!=":
                if flag not in parent_use and flag not in other_use:
                    if is_valid_flag(flag):
                        tokens.append(x)
                        conditional.setdefault("not_equal", set()).add(flag)
                    else:
                        if flag in self.missing_disabled:
                            tokens.append(x)
                            conditional.setdefault("not_equal", set()).add(flag)
                elif flag in parent_use:
                    if flag not in other_use:
                        if not is_valid_flag(flag):
                            if flag in self.missing_enabled:
                                tokens.append(x)
                                conditional.setdefault("not_equal", set()).add(flag)
                    else:
                        tokens.append(x)
                        conditional.setdefault("not_equal", set()).add(flag)
            elif operator == "!?":
                if flag not in parent_use:
                    if flag not in other_use:
                        if not is_valid_flag(flag) and flag in self.missing_enabled:
                            tokens.append(x)
                            conditional.setdefault("disabled", set()).add(flag)
                    else:
                        tokens.append(x)
                        conditional.setdefault("disabled", set()).add(flag)

        return _intern_use_dep(
            _use_dep(
                tokens,
                self._eapi_attrs,
                enabled_flags=enabled_flags,
                disabled_flags=disabled_flags,
                missing_enabled=self.missing_enabled,
                missing_disabled=self.missing_disabled,
                conditional=conditional,
                required=self.required,
            )
        )

    def _eval_qa_conditionals(self, use_mask, use_force):
        """
        For repoman, evaluate all possible combinations within the constraints
        of the given use.force and use.mask settings. The result may seem
        ambiguous in the sense that the same flag can be in both the enabled
        and disabled sets, but this is useful within the context of how its
        intended to be used by repoman. It is assumed that the caller has
        already ensured that there is no intersection between the given
        use_mask and use_force sets when necessary.
        """
        enabled_flags = set(self.enabled)
        disabled_flags = set(self.disabled)
        missing_enabled = self.missing_enabled
        missing_disabled = self.missing_disabled

        tokens = []
        usedep_re = _get_usedep_re(self._eapi_attrs)

        for x in self.tokens:
            m = usedep_re.match(x)

            operator = m.group("prefix") + m.group("suffix")
            flag = m.group("flag")
            default = m.group("default")
            if default is None:
                default = ""

            if operator == "?":
                if flag not in use_mask:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
            elif operator == "=":
                if flag not in use_mask:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
                if flag not in use_force:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
            elif operator == "!=":
                if flag not in use_force:
                    enabled_flags.add(flag)
                    tokens.append(flag + default)
                if flag not in use_mask:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
            elif operator == "!?":
                if flag not in use_force:
                    disabled_flags.add(flag)
                    tokens.append("-" + flag + default)
            else:
                tokens.append(x)

        return _intern_use_dep(
            _use_dep(
                tokens,
                self._eapi_attrs,
                enabled_flags=enabled_flags,
                disabled_flags=disabled_flags,
                missing_enabled=missing_enabled,
                missing_disabled=missing_disabled,
                required=self.required,
            )
        )


# Weak references, so that an entry is released together with the last user
# of the value that it holds.
_use_dep_intern_cache = weakref.WeakValueDictionary()


def _intern_use_dep(use_dep):
    """
    Return a canonical instance which is equal by value to the given
    _use_dep instance (possibly the given instance itself).
    """
    conditional = use_dep.conditional
    key = (
        use_dep.tokens,
        use_dep._eapi_attrs,
        use_dep.required,
        use_dep.enabled,
        use_dep.disabled,
        use_dep.missing_enabled,
        use_dep.missing_disabled,
        (
            None
            if conditional is None
            else tuple(
                getattr(conditional, k, None)
                for k in _use_dep._conditionals_class.__slots__
            )
        ),
    )
    cached = _use_dep_intern_cache.get(key)
    if cached is not None:
        return cached
    _use_dep_intern_cache[key] = use_dep
    return use_dep


# Atom instances are immutable, apart from the lazily computed without_use
# cache. There are two caches because there are two ways to reach a canonical
# instance: by the parsed state of an instance which already exists, and by
# the arguments which would construct one. Their keys are not interchangeable,
# so they must not share a dict.
_atom_intern_cache = weakref.WeakValueDictionary()
_atom_ctor_cache = weakref.WeakValueDictionary()


def _atom_intern_key(atom):
    unevaluated_atom = atom._unevaluated_atom
    orig_atom = atom._orig_atom
    blocker = atom._blocker_obj
    return (
        atom._string,
        atom._eapi,
        atom._extended_syntax,
        atom._repo,
        atom._build_id,
        atom._use,
        (
            None
            if unevaluated_atom is atom
            else (unevaluated_atom._string, unevaluated_atom._eapi)
        ),
        None if orig_atom is None else (orig_atom._string, orig_atom._eapi),
        None if blocker is None else blocker.overlap.forbid,
    )


def _intern_atom(atom):
    """
    Return a canonical instance which is equal by value to the given Atom
    instance (possibly the given instance itself).
    """
    key = _atom_intern_key(atom)
    cached = _atom_intern_cache.get(key)
    if cached is not None:
        return cached
    _atom_intern_cache[key] = atom
    return atom


def _atom_ctor_key(
    cls, s, unevaluated_atom, allow_wildcard, allow_repo, _use, eapi, allow_build_id
):
    """
    Cache key for Atom instances created via the Atom constructor. The
    parsed state of an Atom is fully determined by these arguments, so
    instances that share a key are interchangeable. Atom instances hash by
    string alone, so they are reduced to (string, eapi) pairs here in order
    to avoid conflating atoms which differ in EAPI.

    cls is included so that a subclass's constructor can never be handed
    back a plain Atom (or another subclass's instance) found under the same
    key; the cache stays partitioned per class.

    Return None for an argument which the constructor accepts but which
    cannot be part of a key. Everything else it accepts is a string, a flag,
    a class or a _use_dep, all of which are hashable.
    """
    if type(s) is not str:
        return None
    if unevaluated_atom is not None:
        if not isinstance(unevaluated_atom, Atom):
            return None
        unevaluated_atom = (unevaluated_atom._string, unevaluated_atom._eapi)
    return (
        cls,
        s,
        unevaluated_atom,
        allow_wildcard,
        allow_repo,
        _use,
        eapi,
        allow_build_id,
    )


class Atom:
    __slots__ = (
        "__weakref__",
        "_blocker_obj",
        "_build_id",
        "_cp",
        "_cpv",
        "_eapi",
        "_extended_syntax",
        "_intern_key",
        "_operator",
        "_orig_atom",
        "_repo",
        "_slot",
        "_slot_operator",
        "_string",
        "_sub_slot",
        "_unevaluated_atom",
        "_use",
        "_version",
        "_without_use",
    )

    def __str__(self) -> str:
        return self._string

    def __repr__(self) -> str:
        return f"Atom({self._string!r})"

    def __eq__(self, value: object) -> bool:
        if isinstance(value, Atom):
            return self._string == value._string
        if isinstance(value, str):
            return self._string == value
        return super().__eq__(value)

    def __hash__(self) -> int:
        return hash(self._string)

    @property
    def category(self) -> str:
        """Return the category part of the atom (e.g., 'dev-libs' from 'dev-libs/foo')."""
        return self._cp.partition("/")[0]

    @property
    def package_name(self) -> str:
        """Return the package name part of the atom (e.g., 'foo' from 'dev-libs/foo')."""
        return self._cp.split("/")[1]

    @property
    def cp(self) -> str:
        """Category/Package string."""
        return self._cp

    @property
    def cpv(self) -> str:
        """Category/Package-Version string."""
        return self._cpv

    @property
    def is_versioned(self) -> bool:
        """True if atom specifies a version."""
        return self._version is not None

    @property
    def version(self) -> Optional[str]:
        """Version string."""
        return self._version

    @property
    def repo(self) -> Optional[str]:
        """Repository name."""
        return self._repo

    @property
    def slot(self) -> Optional[str]:
        """Slot name."""
        return self._slot

    @property
    def sub_slot(self) -> Optional[str]:
        """Sub-slot name."""
        return self._sub_slot

    @property
    def slot_operator(self) -> Optional[str]:
        """Slot operator (= or *)."""
        return self._slot_operator

    @property
    def operator(self) -> Optional[str]:
        """Version operator (=, >=, <, etc.)."""
        return self._operator

    @property
    def blocker(self) -> Optional["_blocker"]:
        """Blocker information."""
        return self._blocker_obj

    @property
    def eapi(self) -> Optional[str]:
        """EAPI version."""
        return self._eapi

    @property
    def extended_syntax(self) -> bool:
        """Whether this atom uses extended syntax."""
        return self._extended_syntax

    @property
    def build_id(self) -> Optional[int]:
        """Build ID."""
        return self._build_id

    @property
    def use(self) -> Optional["_use_dep"]:
        """USE dependencies."""
        return self._use

    @property
    def without_use(self) -> "Atom":
        """Atom without USE dependencies."""
        try:
            return self._without_use
        except AttributeError:
            pass
        if self._use is None:
            if (
                self._unevaluated_atom is not self
                and self._unevaluated_atom.use is not None
                # unevaluated_atom.use is used for IUSE checks when matching
                # packages, so it must not propagate to without_use
            ):
                result = Atom(
                    str(self),
                    allow_wildcard=self._extended_syntax,
                    allow_repo=self.repo is not None,
                )
            else:
                result = self
        else:
            s = str(self)
            result = Atom(s[: s.index("[")], allow_repo=self.repo is not None)
        self._without_use = result
        return result

    @property
    def unevaluated_atom(self) -> "Atom":
        """The original unevaluated atom."""
        return self._unevaluated_atom

    @property
    def orig_atom(self) -> Optional["Atom"]:
        """For virtual-expanded atoms, the original pre-expansion atom."""
        return self._orig_atom

    # Type discrimination properties
    @property
    def package(self) -> bool:
        """Distinguishes package atoms from other atom types (like soname atoms)."""
        return True

    @property
    def soname(self) -> bool:
        """Distinguishes soname atoms from other atom types."""
        return False

    class _blocker:
        __slots__ = ("overlap",)

        class _overlap:
            __slots__ = ("forbid",)

            def __init__(self, forbid=False):
                self.forbid = forbid

        def __init__(self, forbid_overlap=False):
            self.overlap = self._overlap(forbid=forbid_overlap)

    def _validate_conditional_flags(self, is_valid_flag):
        """Raise if a USE-conditional flag in this atom is not in IUSE.

        Mirrors the check the regex path performs in __init__.
        """
        for conditional_type, flags in self._use.conditional.items():
            for flag in flags:
                if is_valid_flag(flag):
                    continue
                conditional_str = _use_dep._conditional_strings[conditional_type]
                raise InvalidAtom(
                    f"USE flag '{flag}' referenced in conditional "
                    f"'{conditional_str % flag}' in atom '{self}' is not in IUSE",
                    category="IUSE.missing",
                )

    def _c_fast_init(self, catom, eapi, eapi_attrs, is_valid_flag, unevaluated_atom):
        """Populate this Atom from a C scan_atom result.

        Raises InvalidAtom/TypeError for the same cases as the regex path.
        """
        use_tokens = catom.use
        if use_tokens is not None:
            # _use_dep validates conflicting flags, same as the regex path.
            self._use = _intern_use_dep(_use_dep(list(use_tokens), eapi_attrs))
        else:
            self._use = None

        _c_fill_atom_fields(self, catom, eapi)
        self._unevaluated_atom = unevaluated_atom if unevaluated_atom else self

        if eapi is None:
            return

        if not isinstance(eapi, str):
            raise TypeError(
                f"expected eapi argument of {str}, got {type(eapi)}: {eapi}"
            )

        if self._slot and not eapi_attrs.slot_deps:
            raise InvalidAtom(
                f"Slot deps are not allowed in EAPI {eapi}: '{self}'",
                category="EAPI.incompatible",
            )

        if self._use:
            if not eapi_attrs.use_deps:
                raise InvalidAtom(
                    f"Use deps are not allowed in EAPI {eapi}: '{self}'",
                    category="EAPI.incompatible",
                )
            if not eapi_attrs.use_dep_defaults and (
                self._use.missing_enabled or self._use.missing_disabled
            ):
                raise InvalidAtom(
                    f"Use dep defaults are not allowed in EAPI {eapi}: '{self}'",
                    category="EAPI.incompatible",
                )
            if is_valid_flag is not None and self._use.conditional:
                self._validate_conditional_flags(is_valid_flag)

        if (
            self._blocker_obj
            and self._blocker_obj.overlap.forbid
            and not eapi_attrs.strong_blocks
        ):
            raise InvalidAtom(
                f"Strong blocks are not allowed in EAPI {eapi}: '{self}'",
                category="EAPI.incompatible",
            )

    def __new__(
        cls,
        s=None,
        unevaluated_atom=None,
        allow_wildcard=False,
        allow_repo=None,
        _use=None,
        eapi=None,
        is_valid_flag=None,
        allow_build_id=None,
        orig_atom=None,
    ):
        # An is_valid_flag callable makes the constructor raise for USE
        # conditionals which are not in IUSE, so those instances are not
        # interchangeable with the ones that skip the check.
        if s is None or is_valid_flag is not None or orig_atom is not None:
            return object.__new__(cls)

        key = _atom_ctor_key(
            cls,
            s,
            unevaluated_atom,
            allow_wildcard,
            allow_repo,
            _use,
            eapi,
            allow_build_id,
        )
        if key is None:
            return object.__new__(cls)

        cached = _atom_ctor_cache.get(key)
        if cached is not None:
            return cached

        instance = object.__new__(cls)
        # Remember the key, so that __init__ can add the fully initialized
        # instance to the cache.
        instance._intern_key = key
        return instance

    def _finish_intern(self):
        """
        Add a newly initialized instance to the intern cache, if __new__
        found it eligible.
        """
        try:
            key = self._intern_key
        except AttributeError:
            return
        # The cache holds the only reference to the key from here on.
        del self._intern_key
        _atom_ctor_cache[key] = self

    def __init__(
        self,
        s,
        unevaluated_atom=None,
        allow_wildcard=False,
        allow_repo=None,
        _use=None,
        eapi=None,
        is_valid_flag=None,
        allow_build_id=None,
        orig_atom=None,
    ):
        if getattr(self, "_string", None) is not None:
            # __new__ returned an instance from the intern cache, which is
            # already initialized with an identical set of arguments. Only
            # an initialized instance has _string, and only a fully
            # initialized one reaches the cache.
            return

        if isinstance(s, Atom):
            # This is an efficiency assertion, to ensure that the Atom
            # constructor is not called redundantly.
            raise TypeError(_("Expected %s, got %s") % (str, type(s)))

        if isinstance(s, bytes):
            s = s.decode("utf-8", "replace")

        self._string = s

        eapi_attrs = _get_eapi_attrs(eapi)
        atom_re = _get_atom_re(eapi_attrs)

        self._eapi = eapi
        if eapi is not None:
            # If allow_repo is not set, use default from eapi
            if allow_repo is None:
                allow_repo = eapi_attrs.repo_deps
        else:
            # These parameters have "smart" defaults that are only
            # applied when the caller does not explicitly pass in a
            # True or False value.
            if allow_repo is None:
                allow_repo = True
            if allow_build_id is None:
                allow_build_id = True

        # Try the C fast path. scan_atom raises ValueError for anything it
        # can't handle (wildcards, repo specs, build-ids); we fall through to
        # the regex path. allow_wildcard is safe: __init__ tries strict regex
        # first, so actual wildcard atoms fail scan_atom and fall back naturally.
        if (
            _c_dep_parser is not None
            and _use is None
            and orig_atom is None
            and (eapi is None or eapi_attrs.slot_operator)
        ):
            try:
                catom = _c_dep_parser.scan_atom(s)
            except ValueError:
                catom = None
            if catom is not None:
                self._c_fast_init(
                    catom, eapi, eapi_attrs, is_valid_flag, unevaluated_atom
                )
                self._finish_intern()
                return

        if s[:1] == "!":
            blocker = self._blocker(forbid_overlap=s[1:2] == "!")
            if blocker.overlap.forbid:
                s = s[2:]
            else:
                s = s[1:]
        else:
            blocker = None
        self._blocker_obj = blocker
        m = atom_re.match(s)
        build_id = None
        extended_syntax = False
        extended_version = None
        if m is None:
            if allow_wildcard:
                atom_re = _get_atom_wildcard_re(eapi_attrs)
                m = atom_re.match(s)
                if m is None:
                    raise InvalidAtom(self._string)
                m_group = m.group
                if m_group("star") is not None:
                    op = "=*"
                    cpv = m_group("star")[1:]
                    extended_version = m_group("version")
                    # Drop trailing "-{version}" from the cpv to get cp.
                    cp = cpv[: -(len(extended_version) + 1)]
                else:
                    op = None
                    cpv = cp = m_group("simple")
                    if m_group(atom_re.groupindex["simple"] + 3) is not None:
                        raise InvalidAtom(self._string)
                if cpv.find("**") != -1:
                    raise InvalidAtom(self._string)
                slot = m_group("slot")
                repo = m_group("repo")
                use_str = None
                extended_syntax = True
            else:
                raise InvalidAtom(self._string)
        elif m.group("op") is not None:
            m_group = m.group
            base = atom_re.groupindex["op"]
            op = m_group(base + 1)
            cpv = m_group(base + 2)
            cp = m_group(base + 3)
            slot = m_group("slot")
            repo = m_group("repo")
            use_str = m_group("usedeps")
            version = m_group(base + 4)
            if version is not None:
                if allow_build_id:
                    cpv_build_id = cpv
                    cpv = cp
                    cp = cp[: -len(version)]
                    build_id = cpv_build_id[len(cpv) + 1 :]
                    if len(build_id) > 1 and build_id[:1] == "0":
                        # Leading zeros are not allowed.
                        raise InvalidAtom(self._string)
                    try:
                        build_id = int(build_id)
                    except ValueError:
                        raise InvalidAtom(self._string)
                else:
                    raise InvalidAtom(self._string)
        elif m.group("star") is not None:
            base = atom_re.groupindex["star"]
            op = "=*"
            m_group = m.group
            cpv = m_group(base + 1)
            cp = m_group(base + 2)
            slot = m_group("slot")
            repo = m_group("repo")
            use_str = m_group("usedeps")
            if m_group(base + 3) is not None:
                raise InvalidAtom(self._string)
        elif m.group("simple") is not None:
            op = None
            m_group = m.group
            cpv = cp = m_group(atom_re.groupindex["simple"] + 1)
            slot = m_group("slot")
            repo = m_group("repo")
            use_str = m_group("usedeps")
            if m_group(atom_re.groupindex["simple"] + 2) is not None:
                raise InvalidAtom(self._string)

        else:
            raise AssertionError(_("required group not found in atom: '%s'") % self)
        self._cp = cp
        self._cpv = cpv
        if cpv == cp:
            # unversioned: simple cp or extended-syntax wildcard
            self._version = extended_version
        else:
            # versioned: strip "cp-" prefix to get the version string
            self._version = cpv[len(cp) + 1 :]
        self._repo = repo
        if slot is None:
            self._slot = None
            self._sub_slot = None
            self._slot_operator = None
        else:
            slot_re = _get_slot_dep_re(eapi_attrs)
            slot_match = slot_re.match(slot)
            if slot_match is None:
                raise InvalidAtom(self._string)
            if eapi_attrs.slot_operator:
                self._slot = slot_match.group("main_slot")
                self._sub_slot = slot_match.group("sub_slot")
                self._slot_operator = slot_match.group("slot_operator")
                if self.slot is not None and self.slot_operator == "*":
                    raise InvalidAtom(self._string)
                # since both parts are optional, we could theoretically match on nothing
                if self.slot is None and self.slot_operator is None:
                    raise InvalidAtom(self._string)
            else:
                self._slot = slot
                self._sub_slot = None
                self._slot_operator = None
        self._operator = op
        self._extended_syntax = extended_syntax
        self._build_id = build_id

        if not (repo is None or allow_repo):
            raise InvalidAtom(self._string)

        if use_str is not None:
            if _use is not None:
                use = _use
            else:
                use = _intern_use_dep(_use_dep(use_str[1:-1].split(","), eapi_attrs))
        else:
            use = None

        self._use = use

        if unevaluated_atom:
            self._unevaluated_atom = unevaluated_atom
        else:
            self._unevaluated_atom = self

        self._orig_atom = orig_atom

        if eapi is not None:
            if not isinstance(eapi, str):
                raise TypeError(
                    "expected eapi argument of " + f"{str}, got {type(eapi)}: {eapi}"
                )
            if self.slot and not eapi_attrs.slot_deps:
                raise InvalidAtom(
                    _("Slot deps are not allowed in EAPI %s: '%s'") % (eapi, self),
                    category="EAPI.incompatible",
                )
            if self.use:
                if not eapi_attrs.use_deps:
                    raise InvalidAtom(
                        _("Use deps are not allowed in EAPI %s: '%s'") % (eapi, self),
                        category="EAPI.incompatible",
                    )
                elif not eapi_attrs.use_dep_defaults and (
                    self.use.missing_enabled or self.use.missing_disabled
                ):
                    raise InvalidAtom(
                        _("Use dep defaults are not allowed in EAPI %s: '%s'")
                        % (eapi, self),
                        category="EAPI.incompatible",
                    )
                if is_valid_flag is not None and self.use.conditional:
                    invalid_flag = None
                    try:
                        for conditional_type, flags in self.use.conditional.items():
                            for flag in flags:
                                if not is_valid_flag(flag):
                                    invalid_flag = (conditional_type, flag)
                                    raise StopIteration()
                    except StopIteration:
                        pass
                    if invalid_flag is not None:
                        conditional_type, flag = invalid_flag
                        conditional_str = _use_dep._conditional_strings[
                            conditional_type
                        ]
                        msg = _(
                            "USE flag '%s' referenced in "
                            + "conditional '%s' in atom '%s' is not in IUSE"
                        ) % (flag, conditional_str % flag, self)
                        raise InvalidAtom(msg, category="IUSE.missing")
            if (
                self.blocker
                and self.blocker.overlap.forbid
                and not eapi_attrs.strong_blocks
            ):
                raise InvalidAtom(
                    _("Strong blocks are not allowed in EAPI %s: '%s'") % (eapi, self),
                    category="EAPI.incompatible",
                )

        self._finish_intern()

    @property
    def slot_operator_built(self) -> bool:
        """
        Returns True if slot_operator == "=" and sub_slot is not None.
        NOTE: foo/bar:2= is unbuilt and returns False, whereas foo/bar:2/2=
        is built and returns True.
        """
        return self.slot_operator == "=" and self.sub_slot is not None

    def with_cp(self, cp: str) -> "Atom":
        return Atom(
            str(self).replace(self.cp, cp, 1),
            allow_wildcard=True,
            allow_repo=self.repo is not None,
        )

    @property
    def without_repo(self) -> "Atom":
        if self.repo is None:
            return self
        return Atom(
            str(self).replace(_repo_separator + self.repo, "", 1), allow_wildcard=True
        )

    @property
    def without_slot(self) -> "Atom":
        if self.slot is None and self.slot_operator is None:
            return self
        atom = remove_slot(str(self))
        if self.repo is not None:
            atom += _repo_separator + self.repo
        if self.use is not None:
            atom += str(self.use)
        return Atom(atom, allow_repo=True, allow_wildcard=True)

    def with_repo(self, repo) -> "Atom":
        atom = remove_slot(str(self))
        if self.slot is not None or self.slot_operator is not None:
            atom += _slot_separator
            if self.slot is not None:
                atom += self.slot
            if self.sub_slot is not None:
                atom += f"/{self.sub_slot}"
            if self.slot_operator is not None:
                atom += self.slot_operator
        atom += _repo_separator + repo
        if self.use is not None:
            atom += str(self.use)
        return Atom(atom, allow_repo=True, allow_wildcard=True)

    def with_slot(self, slot) -> "Atom":
        atom = remove_slot(str(self)) + _slot_separator + slot
        if self.repo is not None:
            atom += _repo_separator + self.repo
        if self.use is not None:
            atom += str(self.use)
        return Atom(atom, allow_repo=True, allow_wildcard=True)

    def intersects(self, other: "Atom") -> bool:
        """
        Atoms with different cpv, operator or use attributes cause this method
        to return False even though there may actually be some intersection.
        TODO: Detect more forms of intersection.
        @param other: The package atom to match
        @type other: Atom
        @rtype: Boolean
        @return: True if this atom and the other atom intersect,
                False otherwise.
        """
        if not isinstance(other, Atom):
            raise TypeError(f"expected {Atom}, got {type(other)}")

        if self == other:
            return True

        if (
            self.cp != other.cp
            or self.use != other.use
            or self.operator != other.operator
            or self.cpv != other.cpv
        ):
            return False

        if self.slot is None or other.slot is None or self.slot == other.slot:
            return True

        return False

    def evaluate_conditionals(self, use: set) -> "Atom":
        """
        Create an atom instance with any USE conditionals evaluated.
        @param use: The set of enabled USE flags
        @type use: set
        @rtype: Atom
        @return: an atom instance with any USE conditionals evaluated
        """
        if not (self.use and self.use.conditional):
            return self
        atom = remove_slot(str(self))
        if self.slot is not None or self.slot_operator is not None:
            atom += _slot_separator
            if self.slot is not None:
                atom += self.slot
            if self.sub_slot is not None:
                atom += f"/{self.sub_slot}"
            if self.slot_operator is not None:
                atom += self.slot_operator
        use_dep = self.use.evaluate_conditionals(use)
        atom += str(use_dep)
        return Atom(
            atom,
            unevaluated_atom=self,
            allow_repo=(self.repo is not None),
            _use=use_dep,
            orig_atom=self._orig_atom,
        )

    def violated_conditionals(
        self, other_use: set, is_valid_flag: callable, parent_use=None
    ) -> "Atom":
        """
        Create an atom instance with any USE conditional removed, that is
        satisfied by other_use.
        @param other_use: The set of enabled USE flags
        @type other_use: set
        @param is_valid_flag: Function that decides if a use flag is referenceable in use deps
        @type is_valid_flag: function
        @param parent_use: Set of enabled use flags of the package requiring this atom
        @type parent_use: set
        @rtype: Atom
        @return: an atom instance with any satisfied USE conditionals removed
        """
        if not self.use:
            return self
        atom = remove_slot(str(self))
        if self.slot is not None or self.slot_operator is not None:
            atom += _slot_separator
            if self.slot is not None:
                atom += self.slot
            if self.sub_slot is not None:
                atom += f"/{self.sub_slot}"
            if self.slot_operator is not None:
                atom += self.slot_operator
        use_dep = self.use.violated_conditionals(other_use, is_valid_flag, parent_use)
        atom += str(use_dep)
        return Atom(
            atom,
            unevaluated_atom=self,
            allow_repo=(self.repo is not None),
            _use=use_dep,
            orig_atom=self._orig_atom,
        )

    def _eval_qa_conditionals(self, use_mask, use_force):
        if not (self.use and self.use.conditional):
            return self
        atom = remove_slot(str(self))
        if self.slot is not None or self.slot_operator is not None:
            atom += _slot_separator
            if self.slot is not None:
                atom += self.slot
            if self.sub_slot is not None:
                atom += f"/{self.sub_slot}"
            if self.slot_operator is not None:
                atom += self.slot_operator
        use_dep = self.use._eval_qa_conditionals(use_mask, use_force)
        atom += str(use_dep)
        return Atom(
            atom,
            unevaluated_atom=self,
            allow_repo=(self.repo is not None),
            _use=use_dep,
            orig_atom=self._orig_atom,
        )

    def __copy__(self):
        """Immutable, so returns self."""
        return self

    def __deepcopy__(self, memo=None):
        """Immutable, so returns self."""
        memo[id(self)] = self
        return self

    def match(self, pkg: "Package") -> bool:
        """
        Check if the given package instance matches this atom.

        @param pkg: a Package instance
        @return: True if this atom matches pkg, otherwise False
        """
        return bool(match_from_list(self, (pkg,)))


_extended_cp_re_cache = {}


def extended_cp_match(extended_cp, other_cp):
    """
    Checks if an extended syntax cp matches a non extended cp
    """
    # Escape special '+' and '.' characters which are allowed in atoms,
    # and convert '*' to regex equivalent.
    global _extended_cp_re_cache
    extended_cp_re = _extended_cp_re_cache.get(extended_cp)
    if extended_cp_re is None:
        extended_cp_re = re.compile(
            "^" + re.escape(extended_cp).replace(r"\*", "[^/]*") + "$", re.ASCII
        )
        _extended_cp_re_cache[extended_cp] = extended_cp_re
    return extended_cp_re.match(other_cp) is not None


class ExtendedAtomDict(portage.cache.mappings.MutableMapping):
    """
    dict() wrapper that supports extended atoms as keys and allows lookup
    of a normal cp against other normal cp and extended cp.
    The value type has to be given to __init__ and is assumed to be the same
    for all values.
    """

    __slots__ = ("_extended", "_normal", "_value_class")

    def __init__(self, value_class):
        self._extended = {}
        self._normal = {}
        self._value_class = value_class

    def copy(self):
        result = self.__class__(self._value_class)
        result._extended.update(self._extended)
        result._normal.update(self._normal)
        return result

    def __iter__(self):
        yield from self._normal
        yield from self._extended

    def iteritems(self):
        try:
            yield from self._normal.items()
            yield from self._extended.items()
        except AttributeError:
            pass  # FEATURES=python-trace

    def __delitem__(self, cp):
        if "*" in cp:
            return self._extended.__delitem__(cp)
        return self._normal.__delitem__(cp)

    keys = __iter__
    items = iteritems

    def __len__(self):
        return len(self._normal) + len(self._extended)

    def setdefault(self, cp, default=None):
        if "*" in cp:
            return self._extended.setdefault(cp, default)
        return self._normal.setdefault(cp, default)

    def __getitem__(self, cp):
        if not isinstance(cp, str):
            raise KeyError(cp)

        if "*" in cp:
            return self._extended[cp]

        ret = self._value_class()
        normal_match = self._normal.get(cp)
        match = False

        if normal_match is not None:
            match = True
            if hasattr(ret, "update"):
                ret.update(normal_match)
            elif hasattr(ret, "extend"):
                ret.extend(normal_match)
            else:
                raise NotImplementedError()

        for extended_cp in self._extended:
            if extended_cp_match(extended_cp, cp):
                match = True
                if hasattr(ret, "update"):
                    ret.update(self._extended[extended_cp])
                elif hasattr(ret, "extend"):
                    ret.extend(self._extended[extended_cp])
                else:
                    raise NotImplementedError()

        if not match:
            raise KeyError(cp)

        return ret

    def get(self, cp, default=None):
        # Most lookups are misses on a normal cp. Answer those without
        # the cost of raising and catching KeyError.
        if not self._extended and isinstance(cp, str) and cp not in self._normal:
            return default
        try:
            return self[cp]
        except KeyError:
            return default

    def __setitem__(self, cp, val):
        if "*" in cp:
            self._extended[cp] = val
        else:
            self._normal[cp] = val

    def __eq__(self, other):
        return (
            self._value_class == other._value_class
            and self._extended == other._extended
            and self._normal == other._normal
        )

    def clear(self):
        self._extended.clear()
        self._normal.clear()


def get_operator(mydep: Union[str, Atom]) -> Optional[str]:
    """
    Return the operator used in a depstring.

    Example usage:
            >>> from portage.dep import *
            >>> get_operator(">=test-1.0")
            '>='

    @param mydep: The dep string to check
    @return: The operator. One of:
            '~', '=', '>', '<', '=*', '>=', or '<='

    .. deprecated::
        Use ``Atom.operator`` directly.
    """
    warnings.warn(
        "get_operator() is deprecated, use Atom.operator instead",
        UserWarning,
        stacklevel=2,
    )
    if not isinstance(mydep, Atom):
        mydep = Atom(mydep)

    return mydep.operator


def dep_getcpv(mydep: Union[str, Atom]) -> str:
    """
    Return the category-package-version with any operators/slot specifications stripped off

    Example usage:
            >>> dep_getcpv('>=media-libs/test-3.0')
            'media-libs/test-3.0'

    @param mydep: The depstring
    @return: The depstring with the operator removed

    .. deprecated::
        Use ``Atom.cpv`` directly.
    """
    warnings.warn(
        "dep_getcpv() is deprecated, use Atom.cpv instead",
        UserWarning,
        stacklevel=2,
    )
    if not isinstance(mydep, Atom):
        mydep = Atom(mydep)

    return mydep.cpv


def dep_getslot(mydep: Union[str, Atom]) -> Optional[str]:
    """
    Retrieve the slot on a depend.

    Example usage:
            >>> dep_getslot('app-misc/test:3')
            '3'

    @param mydep: The depstring to retrieve the slot of
    @return: The slot
    """
    if isinstance(mydep, Atom):
        return mydep.slot

    # remove repo_name if present
    mydep = mydep.split(_repo_separator)[0]

    colon = mydep.find(_slot_separator)
    if colon != -1:
        bracket = mydep.find("[", colon)
        if bracket == -1:
            return mydep[colon + 1 :]
        return mydep[colon + 1 : bracket]
    return None


def dep_getrepo(mydep: Union[str, Atom]) -> Optional[str]:
    """
    Retrieve the repo on a depend.

    @param mydep: The depstring to retrieve the repository of
    @return: The repository name

    Example usage:
            >>> dep_getrepo('app-misc/test::repository')
            'repository'
    """
    if isinstance(mydep, Atom):
        return mydep.repo

    # Handle string case
    colon = mydep.find(_repo_separator)
    if colon != -1:
        bracket = mydep.find("[", colon)
        if bracket == -1:
            return mydep[colon + 2 :]
        return mydep[colon + 2 : bracket]

    return None


def remove_slot(mydep: Union[str, Atom]) -> str:
    """
    Removes dep components from the right side of an atom:
            - slot
            - use
            - repo
    And repo_name from the left side.
    """
    if isinstance(mydep, Atom):
        mydep = str(mydep)
    colon = mydep.find(_slot_separator)
    if colon != -1:
        mydep = mydep[:colon]
    else:
        bracket = mydep.find("[")
        if bracket != -1:
            mydep = mydep[:bracket]
    return mydep


def dep_getusedeps(depend: Union[str, Atom]) -> tuple[str, ...]:
    """
    Pull a listing of USE Dependencies out of a dep atom.

    @param depend: The depstring to process
    @return: Tuple of use flags (or () if no flags exist)

    Example usage:
            >>> dep_getusedeps('app-misc/test:3[foo,-bar]')
            ('foo', '-bar')

    .. deprecated::
        Use ``Atom.use.tokens`` directly.
    """
    warnings.warn(
        "dep_getusedeps() is deprecated, use Atom.use.tokens instead",
        UserWarning,
        stacklevel=2,
    )
    depend_str = str(depend)
    use_list = []
    open_bracket = depend_str.find("[")
    # -1 = failure (think c++ string::npos)
    comma_separated = False
    bracket_count = 0
    while open_bracket != -1:
        bracket_count += 1
        if bracket_count > 1:
            raise InvalidAtom(
                _("USE Dependency with more " "than one set of brackets: %s")
                % (depend,)
            )
        close_bracket = depend_str.find("]", open_bracket)
        if close_bracket == -1:
            raise InvalidAtom(_("USE Dependency with no closing bracket: %s") % depend)
        use = depend_str[open_bracket + 1 : close_bracket]
        # foo[1:1] may return '' instead of None, we don't want '' in the result
        if not use:
            raise InvalidAtom(_("USE Dependency with " "no use flag ([]): %s") % depend)
        if not comma_separated:
            comma_separated = "," in use

        if comma_separated and bracket_count > 1:
            raise InvalidAtom(
                _(
                    "USE Dependency contains a mixture of "
                    "comma and bracket separators: %s"
                )
                % depend
            )

        if comma_separated:
            for x in use.split(","):
                if x:
                    use_list.append(x)
                else:
                    raise InvalidAtom(
                        _("USE Dependency with no use " "flag next to comma: %s")
                        % depend
                    )
        else:
            use_list.append(use)

        # Find next use flag
        open_bracket = depend_str.find("[", open_bracket + 1)
    return tuple(use_list)


def isvalidatom(
    atom,
    allow_blockers=False,
    allow_wildcard=False,
    allow_repo=False,
    eapi=None,
    allow_build_id=False,
):
    """
    Check to see if a depend atom is valid

    Example usage:
            >>> isvalidatom('media-libs/test-3.0')
            False
            >>> isvalidatom('>=media-libs/test-3.0')
            True

    @param atom: The depend atom to check against
    @type atom: String or Atom
    @rtype: Boolean
    @return: One of the following:
            1) False if the atom is invalid
            2) True if the atom is valid
    """

    if eapi is not None and isinstance(atom, Atom) and atom.eapi != eapi:
        # We'll construct a new atom with the given eapi.
        atom = str(atom)

    try:
        if not isinstance(atom, Atom):
            atom = Atom(
                atom,
                allow_wildcard=allow_wildcard,
                allow_repo=allow_repo,
                eapi=eapi,
                allow_build_id=allow_build_id,
            )
        if not allow_blockers and atom.blocker:
            return False
        return True
    except InvalidAtom:
        return False


def isjustname(mypkg: Union[str, Atom]) -> bool:
    """
    Checks to see if the atom is only the package name (no version parts).

    Example usage:
            >>> isjustname('=media-libs/test-3.0')
            False
            >>> isjustname('media-libs/test')
            True

    @param mypkg: The package atom to check
    @return: One of the following:
            1) False if the package string is not just the package name
            2) True if it is
    """
    try:
        if not isinstance(mypkg, Atom):
            mypkg = Atom(mypkg)
        return str(mypkg) == mypkg.cp
    except InvalidAtom:
        pass

    for x in str(mypkg).split("-")[-2:]:
        if ververify(x):
            return False
    return True


def isspecific(mypkg: Union[str, Atom]) -> bool:
    """
    Checks to see if a package is in =category/package-version or
    package-version format.

    Example usage:
            >>> isspecific('media-libs/test')
            False
            >>> isspecific('=media-libs/test-3.0')
            True

    @param mypkg: The package depstring to check against
    @return: One of the following:
            1) False if the package string is not specific
            2) True if it is
    """
    try:
        if not isinstance(mypkg, Atom):
            mypkg = Atom(mypkg)
        return str(mypkg) != mypkg.cp
    except InvalidAtom:
        pass

    # Fall back to legacy code for backward compatibility.
    return not isjustname(mypkg)


def dep_getkey(mydep: Union[str, Atom]) -> str:
    """
    Return the category/package-name of a depstring.

    Example usage:
            >>> dep_getkey('=media-libs/test-3.0')
            'media-libs/test'

    @param mydep: The depstring to retrieve the category/package-name of
    @return: The package category/package-name
    """
    if not isinstance(mydep, Atom):
        mydep = Atom(mydep, allow_wildcard=True, allow_repo=True)

    return mydep.cp


def match_to_list(mypkg: Union[str, Atom], mylist: list) -> list:
    """
    Searches list for entries that matches the package.

    @param mypkg: The package atom to match
    @param mylist: The list of package atoms to compare against
    @return: A unique list of package atoms that match the given package atom
    """
    matches = set()
    matches_add = matches.add
    pkgs = (mypkg,)
    result = [
        x
        for x in mylist
        if not (x in matches or matches_add(x)) and match_from_list(x, pkgs)
    ]
    return result


def best_match_to_list(mypkg: Union[str, Atom], mylist: list) -> Optional[Atom]:
    """
    Returns the most specific entry that matches the package given.

    @param mypkg: The package atom to check
    @param mylist: The list of package atoms to check against
    @type mylist: List
    @rtype: String
    @return: The package atom which best matches given the following ordering:
            - =cpv      6
            - ~cpv      5
            - =cpv*     4
            - cp:slot   3
            - >cpv      2
            - <cpv      2
            - >=cpv     2
            - <=cpv     2
            - cp        1
            - cp:slot with extended syntax	0
            - cp with extended syntax	-1
    """
    operator_values = {
        "=": 6,
        "~": 5,
        "=*": 4,
        ">": 2,
        "<": 2,
        ">=": 2,
        "<=": 2,
        None: 1,
    }
    maxvalue = -99
    bestm = None
    mypkg_cpv = None
    for x in match_to_list(mypkg, mylist):
        if x.extended_syntax:
            if x.operator == "=*":
                if maxvalue < 0:
                    maxvalue = 0
                    bestm = x
            elif x.slot is not None:
                if maxvalue < -1:
                    maxvalue = -1
                    bestm = x
            else:
                if maxvalue < -2:
                    maxvalue = -2
                    bestm = x
            continue
        if dep_getslot(x) is not None:
            if maxvalue < 3:
                maxvalue = 3
                bestm = x
        op_val = operator_values[x.operator]
        if op_val > maxvalue:
            maxvalue = op_val
            bestm = x
        elif op_val == maxvalue and op_val == 2:
            # For >, <, >=, and <=, the one with the version
            # closest to mypkg is the best match.
            if mypkg_cpv is None:
                try:
                    mypkg_cpv = mypkg.cpv
                except AttributeError:
                    mypkg_cpv = _pkg_str(remove_slot(mypkg))
            if bestm.cpv == mypkg_cpv or bestm.cpv == x.cpv:
                pass
            elif x.cpv == mypkg_cpv:
                bestm = x
            else:
                # Sort the cpvs to find the one closest to mypkg_cpv
                cpv_list = [bestm.cpv, mypkg_cpv, x.cpv]

                def cmp_cpv(cpv1, cpv2):
                    v1 = getattr(cpv1, "version", None) or cpv_getversion(str(cpv1))
                    v2 = getattr(cpv2, "version", None) or cpv_getversion(str(cpv2))
                    return vercmp(v1, v2)

                from portage.util import cmp_sort_key

                cpv_list.sort(key=cmp_sort_key(cmp_cpv))
                if cpv_list[0] is mypkg_cpv or cpv_list[-1] is mypkg_cpv:
                    if cpv_list[1] is x.cpv:
                        bestm = x
                else:
                    # TODO: handle the case where mypkg_cpv is in the middle
                    pass

    return bestm


def match_from_list(mydep: Union[str, Atom], candidate_list):
    """
    Searches list for entries that matches the package.

    @param mydep: The package atom to match
    @type mydep: String
    @param candidate_list: The list of package atoms to compare against
    @type candidate_list: List
    @rtype: List
    @return: A list of package atoms that match the given package atom
    """
    if not candidate_list:
        return []

    if isinstance(mydep, Atom):
        if mydep.blocker:
            mydep = Atom(str(mydep).lstrip("!"), allow_wildcard=True, allow_repo=True)
    else:
        mydep = mydep.lstrip("!")
        mydep = Atom(mydep, allow_wildcard=True, allow_repo=True)

    mycpv = mydep.cpv
    mycpv_cps = catpkgsplit(mycpv)  # Can be None if not specific
    build_id = mydep.build_id

    if not mycpv_cps:
        ver = None
        rev = None
    else:
        cat, pkg, ver, rev = mycpv_cps
        if mydep == mycpv:
            raise KeyError(
                f"Specific key requires an operator ({mydep}) (try adding an '=')"
            )

    if ver and rev:
        operator = mydep.operator
        if not operator:
            from portage.util import writemsg

            writemsg(f"!!! Invalid atom: {mydep}\n", noiselevel=-1)
            return []
    else:
        operator = None

    mylist = []

    if mydep.extended_syntax:
        for x in candidate_list:
            if isinstance(x, Atom):
                cp = x.cp
            elif hasattr(x, "cp"):
                # Package object
                cp = x.cp
            else:
                mysplit = catpkgsplit(remove_slot(x))
                if mysplit is not None:
                    cp = mysplit[0] + "/" + mysplit[1]
                else:
                    cp = None

            if cp is None:
                continue

            if cp == mycpv or extended_cp_match(mydep.cp, cp):
                mylist.append(x)

        if mylist and mydep.operator == "=*":
            candidate_list = mylist
            mylist = []
            # Currently, only \*\w+\* is supported.
            ver = mydep.version[1:-1]

            for x in candidate_list:
                if isinstance(x, Atom):
                    x_ver = x.version
                elif hasattr(x, "version"):
                    # Package object
                    x_ver = x.version
                else:
                    xs = catpkgsplit(remove_slot(x))
                    if xs is None:
                        continue
                    x_ver = "-".join(xs[-2:])
                if ver in x_ver:
                    mylist.append(x)

    elif operator is None:
        for x in candidate_list:
            if isinstance(x, Atom):
                cp = x.cp
            elif hasattr(x, "cp"):
                # Package object
                cp = x.cp
            else:
                mysplit = catpkgsplit(remove_slot(x))
                if mysplit is not None:
                    cp = mysplit[0] + "/" + mysplit[1]
                else:
                    cp = None

            if cp is None:
                continue

            if cp == mydep.cp:
                mylist.append(x)

    elif operator == "=":  # Exact match
        for x in candidate_list:
            if isinstance(x, Atom):
                xcpv = x.cpv
            elif hasattr(x, "cpv"):
                # Package has cpv attribute - use it directly to preserve _pkg_str with build_id
                xcpv = x.cpv
            else:
                xcpv = remove_slot(x)
            if not cpvequal(xcpv, mycpv):
                continue
            if build_id is not None:
                if isinstance(xcpv, _pkg_str) and xcpv.build_id != build_id:
                    continue
            mylist.append(x)

    elif operator == "=*":  # glob match
        # XXX: Nasty special casing for leading zeros
        # Required as =* is a literal prefix match, so can't
        # use vercmp
        myver = mycpv_cps[2].lstrip("0")
        if not myver or not myver[0].isdigit():
            myver = "0" + myver
        if myver == mycpv_cps[2]:
            mycpv_cmp = mycpv
        else:
            # Use replace to preserve the revision part if it exists
            # (mycpv_cps[3] can't be trusted because in contains r0
            # even when the input has no revision part).
            mycpv_cmp = mycpv.replace(
                mydep.cp + "-" + mycpv_cps[2], mydep.cp + "-" + myver, 1
            )
        for x in candidate_list:
            try:
                x.cp
            except AttributeError:
                try:
                    pkg = _pkg_str(remove_slot(x))
                except InvalidData:
                    continue
            else:
                pkg = x

            xs = pkg.cpv_split
            myver = xs[2].lstrip("0")
            if not myver or not myver[0].isdigit():
                myver = "0" + myver
            if myver == xs[2]:
                xcpv = pkg.cpv
            else:
                # Use replace to preserve the revision part if it exists.
                xcpv = pkg.cpv.replace(pkg.cp + "-" + xs[2], pkg.cp + "-" + myver, 1)
            if xcpv.startswith(mycpv_cmp):
                # =* glob matches only on boundaries between version parts,
                # so 1* does not match 10 (bug 560466).
                next_char = xcpv[len(mycpv_cmp) : len(mycpv_cmp) + 1]
                if (
                    not next_char
                    or next_char in "._-"
                    or mycpv_cmp[-1].isdigit() != next_char.isdigit()
                ):
                    mylist.append(x)

    elif operator == "~":  # version, any revision, match
        for x in candidate_list:
            if isinstance(x, _pkg_str):
                xs = x.cpv_split
            elif hasattr(x, "cpv"):
                # Package object
                xs = x.cpv.cpv_split
            else:
                xs = catpkgsplit(remove_slot(x))
            if xs is None:
                raise InvalidData(x)
            if not cpvequal(
                xs[0] + "/" + xs[1] + "-" + xs[2],
                mycpv_cps[0] + "/" + mycpv_cps[1] + "-" + mycpv_cps[2],
            ):
                continue
            if xs[2] != ver:
                continue
            mylist.append(x)

    elif operator in (">", ">=", "<", "<="):
        for x in candidate_list:
            if hasattr(x, "cp"):
                pkg = x
            else:
                try:
                    pkg = _pkg_str(remove_slot(x))
                except InvalidData:
                    continue

            if pkg.cp != mydep.cp:
                continue
            try:
                result = vercmp(pkg.version, mydep.version)
            except ValueError:  # pkgcmp may return ValueError during int() conversion
                from portage.util import writemsg

                writemsg(_("\nInvalid package name: %s\n") % x, noiselevel=-1)
                raise
            if result is None:
                continue
            elif operator == ">":
                if result > 0:
                    mylist.append(x)
            elif operator == ">=":
                if result >= 0:
                    mylist.append(x)
            elif operator == "<":
                if result < 0:
                    mylist.append(x)
            elif operator == "<=":
                if result <= 0:
                    mylist.append(x)
            else:
                raise KeyError(_("Unknown operator: %s") % mydep)
    else:
        raise KeyError(_("Unknown operator: %s") % mydep)

    if mydep.slot is not None:
        candidate_list = mylist
        mylist = []
        for x in candidate_list:
            x_pkg = None
            try:
                x.cpv
            except AttributeError:
                xslot = dep_getslot(x)
                if xslot is not None:
                    try:
                        x_pkg = _pkg_str(remove_slot(x), slot=xslot)
                    except InvalidData:
                        continue
            else:
                x_pkg = x

            if x_pkg is None:
                mylist.append(x)
            else:
                try:
                    x_pkg.slot
                except AttributeError:
                    mylist.append(x)
                else:
                    if _match_slot(mydep, x_pkg):
                        mylist.append(x)

    if mydep.unevaluated_atom.use:
        candidate_list = mylist
        mylist = []
        for x in candidate_list:
            # Only package objects have 'use' and 'iuse' attributes
            if not hasattr(x, "use"):
                mylist.append(x)
                continue

            use = x.use
            if use is not None:
                if mydep.unevaluated_atom.use and not x.iuse.is_valid_flag(
                    mydep.unevaluated_atom.use.required
                ):
                    continue

                if mydep.use:
                    is_valid_flag = x.iuse.is_valid_flag
                    missing_enabled = frozenset(
                        flag
                        for flag in mydep.use.missing_enabled
                        if not is_valid_flag(flag)
                    )
                    missing_disabled = frozenset(
                        flag
                        for flag in mydep.use.missing_disabled
                        if not is_valid_flag(flag)
                    )

                    if mydep.use.enabled:
                        if any(f in mydep.use.enabled for f in missing_disabled):
                            continue
                        need_enabled = mydep.use.enabled - use.enabled
                        if need_enabled:
                            if any(f not in missing_enabled for f in need_enabled):
                                continue

                    if mydep.use.disabled:
                        if any(f in mydep.use.disabled for f in missing_enabled):
                            continue
                        need_disabled = mydep.use.disabled & use.enabled
                        if need_disabled:
                            if any(f not in missing_disabled for f in need_disabled):
                                continue

            mylist.append(x)

    if mydep.repo:
        candidate_list = mylist
        mylist = []
        for x in candidate_list:
            if isinstance(x, Atom):
                repo = x.repo
            elif hasattr(x, "repo"):
                # Package object
                repo = x.repo
            else:
                repo = dep_getrepo(x)
            if repo is not None and repo != _unknown_repo and repo != mydep.repo:
                continue
            mylist.append(x)

    return mylist


def human_readable_required_use(required_use):
    return (
        required_use.replace("^^", "exactly-one-of")
        .replace("||", "any-of")
        .replace("??", "at-most-one-of")
    )


def get_required_use_flags(required_use, eapi=None):
    """
    Returns a set of use flags that are used in the given REQUIRED_USE string

    @param required_use: REQUIRED_USE string
    @type required_use: String
    @rtype: Set
    @return: Set of use flags that are used in the given REQUIRED_USE string
    """

    eapi_attrs = _get_eapi_attrs(eapi)
    if eapi_attrs.required_use_at_most_one_of:
        valid_operators = ("||", "^^", "??")
    else:
        valid_operators = ("||", "^^")

    mysplit = required_use.split()
    level = 0
    stack = [[]]
    need_bracket = False

    used_flags = set()

    def register_token(token):
        token = token.removesuffix("?")
        token = token.removeprefix("!")
        used_flags.add(token)

    for token in mysplit:
        if token == "(":
            need_bracket = False
            stack.append([])
            level += 1
        elif token == ")":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
            if level > 0:
                level -= 1
                l = stack.pop()
                ignore = False
                if stack[level]:
                    if stack[level][-1] in valid_operators or (
                        not isinstance(stack[level][-1], bool)
                        and stack[level][-1][-1] == "?"
                    ):
                        ignore = True
                        stack[level].pop()
                        stack[level].append(True)

                if l and not ignore:
                    stack[level].append(all(x for x in l))
            else:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
        elif token in valid_operators:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
            need_bracket = True
            stack[level].append(token)
        else:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)

            if token[-1] == "?":
                need_bracket = True
                stack[level].append(token)
            else:
                stack[level].append(True)

            register_token(token)

    if level != 0 or need_bracket:
        raise InvalidDependString(_("malformed syntax: '%s'") % required_use)

    return frozenset(used_flags)


class _RequiredUseLeaf:
    __slots__ = ("_satisfied", "_token")

    def __init__(self, token, satisfied):
        self._token = token
        self._satisfied = satisfied

    def tounicode(self):
        return self._token


class _RequiredUseBranch:
    __slots__ = ("_children", "_operator", "_parent", "_satisfied")

    def __init__(self, operator=None, parent=None):
        self._children = []
        self._operator = operator
        self._parent = parent
        self._satisfied = False

    def __bool__(self):
        return self._satisfied

    def tounicode(self):
        include_parens = self._parent is not None
        tokens = []
        if self._operator is not None:
            tokens.append(self._operator)

        if include_parens:
            tokens.append("(")

        complex_nesting = False
        node = self
        while node is not None and not complex_nesting:
            if node._operator in ("||", "^^", "??"):
                complex_nesting = True
            else:
                node = node._parent

        if complex_nesting:
            for child in self._children:
                tokens.append(child.tounicode())
        else:
            for child in self._children:
                if not child._satisfied:
                    tokens.append(child.tounicode())

        if include_parens:
            tokens.append(")")

        return " ".join(tokens)


def get_masked_use(masked_use, use, is_valid_flag=None, eapi=None, matchall=False):
    """
    Returns the set of USE flags that a MASKED_USE string masks for the
    given USE settings. See ebuild(5) for the syntax.

    All conditionals are evaluated against use, before any flag is masked.
    Masking a flag does not satisfy further conditionals, so for example
    "a? ( b ) !b? ( c )" with a, b and c enabled masks only b.

    @param masked_use: MASKED_USE string
    @type masked_use: String
    @param use: Enabled USE flags
    @type use: Iterable
    @param is_valid_flag: Function that decides if a given USE flag may be
        used, both in conditionals and as a masked flag
    @type is_valid_flag: Function
    @param eapi: The EAPI that the string has to comply with
    @type eapi: String
    @param matchall: Treat all conditionals as satisfied, returning every
        flag that could be masked. Useful for validation.
    @type matchall: Bool
    @rtype: frozenset
    @return: The masked USE flags, which may include flags that are not
        members of use
    """
    useflag_re = _get_useflag_re(eapi)

    # Validate every group, whether or not its conditionals are satisfied.
    tokens = use_reduce(
        masked_use,
        matchall=True,
        is_valid_flag=is_valid_flag,
        eapi=eapi,
        flat=True,
    )
    for token in tokens:
        if useflag_re.match(token) is None:
            raise InvalidDependString(_("invalid MASKED_USE token: '%s'") % (token,))
        if is_valid_flag is not None and not is_valid_flag(token):
            raise InvalidDependString(
                _("MASKED_USE flag '%s' is not in IUSE") % (token,)
            )
    if matchall:
        return frozenset(tokens)
    return frozenset(get_masked_use_reasons(masked_use, use))


def get_masked_use_reasons(masked_use, use):
    """
    Returns why each flag that a MASKED_USE string masks is masked.

    The masked_use string is expected to have been validated by
    get_masked_use() already. The conditionals are evaluated against use,
    before any flag is masked.

    @param masked_use: MASKED_USE string
    @type masked_use: String
    @param use: Enabled USE flags
    @type use: Iterable
    @rtype: dict
    @return: A dict that maps each masked flag to the conditionals that
        mask it, as a tuple of flag names from the outermost conditional
        inwards. A flag name is prefixed with "-" if its conditional is
        negated, so "!a? ( b? ( c ) )" maps c to ("-a", "b"). A flag that
        is masked by more than one group keeps the conditionals of the
        first one. A flag outside of any conditional maps to ().
    """
    use = frozenset(use)
    reasons = {}
    # Each entry is the conditional of an open group, or None for a group
    # without one, or False when the group's conditional is not satisfied.
    stack = []
    conditional = None
    for token in masked_use.split():
        if token == "(":
            stack.append(conditional)
            conditional = None
        elif token == ")":
            stack.pop()
        elif token.endswith("?"):
            flag = token[:-1]
            if flag.startswith("!"):
                flag = flag[1:]
                conditional = False if flag in use else f"-{flag}"
            else:
                conditional = flag if flag in use else False
        elif False not in stack and token not in reasons:
            reasons[token] = tuple(x for x in stack if x is not None)
    return reasons


def check_required_use(required_use, use, iuse_match, eapi=None):
    """
    Checks if the use flags listed in 'use' satisfy all
    constraints specified in 'required_use'.

    @param required_use: REQUIRED_USE string
    @type required_use: String
    @param use: Enabled use flags
    @type use: List
    @param iuse_match: Callable that takes a single flag argument and returns
            True if the flag is matched, false otherwise,
    @type iuse_match: Callable
    @rtype: Bool
    @return: Indicates if REQUIRED_USE constraints are satisfied
    """

    eapi_attrs = _get_eapi_attrs(eapi)
    if eapi_attrs.required_use_at_most_one_of:
        valid_operators = ("||", "^^", "??")
    else:
        valid_operators = ("||", "^^")

    def is_active(token):
        if token.startswith("!"):
            flag = token[1:]
            is_negated = True
        else:
            flag = token
            is_negated = False

        if not flag or not iuse_match(flag):
            if not eapi_attrs.required_use_at_most_one_of and flag == "?":
                msg = _("Operator '??' is not supported with EAPI '%s'") % (eapi,)
                e = InvalidData(msg, category="EAPI.incompatible")
                raise InvalidDependString(msg, errors=(e,))
            msg = _("USE flag '%s' is not in IUSE") % (flag,)
            e = InvalidData(msg, category="IUSE.missing")
            raise InvalidDependString(msg, errors=(e,))

        return (flag in use and not is_negated) or (flag not in use and is_negated)

    def is_satisfied(operator, argument):
        if not argument and eapi_attrs.empty_groups_always_true:
            # || ( ) -> True
            return True

        if operator == "||":
            return True in argument
        if operator == "^^":
            return argument.count(True) == 1
        if operator == "??":
            return argument.count(True) <= 1
        if operator[-1] == "?":
            return False not in argument

    mysplit = required_use.split()
    level = 0
    stack = [[]]
    tree = _RequiredUseBranch()
    node = tree
    need_bracket = False

    for token in mysplit:
        if token == "(":
            if not need_bracket:
                child = _RequiredUseBranch(parent=node)
                node._children.append(child)
                node = child

            need_bracket = False
            stack.append([])
            level += 1
        elif token == ")":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
            if level > 0:
                level -= 1
                l = stack.pop()
                op = None
                if stack[level]:
                    if stack[level][-1] in valid_operators:
                        op = stack[level].pop()
                        satisfied = is_satisfied(op, l)
                        stack[level].append(satisfied)
                        node._satisfied = satisfied

                    elif (
                        not isinstance(stack[level][-1], bool)
                        and stack[level][-1][-1] == "?"
                    ):
                        op = stack[level].pop()
                        if is_active(op[:-1]):
                            satisfied = is_satisfied(op, l)
                            stack[level].append(satisfied)
                            node._satisfied = satisfied
                        else:
                            node._satisfied = True
                            last_node = node._parent._children.pop()
                            if last_node is not node:
                                raise AssertionError("node is not last child of parent")
                            node = node._parent
                            continue

                if op is None:
                    satisfied = False not in l
                    node._satisfied = satisfied
                    if l:
                        stack[level].append(satisfied)

                    if (
                        len(node._children) <= 1
                        or node._parent._operator not in valid_operators
                    ):
                        last_node = node._parent._children.pop()
                        if last_node is not node:
                            raise AssertionError("node is not last child of parent")
                        for child in node._children:
                            node._parent._children.append(child)
                            if isinstance(child, _RequiredUseBranch):
                                child._parent = node._parent

                elif not node._children:
                    last_node = node._parent._children.pop()
                    if last_node is not node:
                        raise AssertionError("node is not last child of parent")

                elif len(node._children) == 1 and op in valid_operators:
                    last_node = node._parent._children.pop()
                    if last_node is not node:
                        raise AssertionError("node is not last child of parent")
                    node._parent._children.append(node._children[0])
                    if isinstance(node._children[0], _RequiredUseBranch):
                        node._children[0]._parent = node._parent
                        node = node._children[0]
                        if (
                            node._operator is None
                            and node._parent._operator not in valid_operators
                        ):
                            last_node = node._parent._children.pop()
                            if last_node is not node:
                                raise AssertionError("node is not last child of parent")
                            for child in node._children:
                                node._parent._children.append(child)
                                if isinstance(child, _RequiredUseBranch):
                                    child._parent = node._parent

                node = node._parent
            else:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
        elif token in valid_operators:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)
            need_bracket = True
            stack[level].append(token)
            child = _RequiredUseBranch(operator=token, parent=node)
            node._children.append(child)
            node = child
        else:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % required_use)

            if token[-1] == "?":
                need_bracket = True
                stack[level].append(token)
                child = _RequiredUseBranch(operator=token, parent=node)
                node._children.append(child)
                node = child
            else:
                satisfied = is_active(token)
                stack[level].append(satisfied)
                node._children.append(_RequiredUseLeaf(token, satisfied))

    if level != 0 or need_bracket:
        raise InvalidDependString(_("malformed syntax: '%s'") % required_use)

    tree._satisfied = False not in stack[0]
    return tree


def extract_affecting_use(mystr, atom, eapi=None):
    """
    Take a dep string and an atom and return the use flags
    that decide if the given atom is in effect.

    @param mystr: The dependency string
    @type mystr: String
    @param atom: The atom to get into effect
    @type atom: String
    @rtype: Set of strings
    @return: Set of use flags affecting given atom

    Example usage:
            >>> extract_affecting_use('sasl? ( dev-libs/cyrus-sasl ) \
                    !minimal? ( cxx? ( dev-libs/cyrus-sasl ) )', 'dev-libs/cyrus-sasl')
            {'cxx', 'minimal', 'sasl'}
    """
    useflag_re = _get_useflag_re(eapi)
    mysplit = mystr.split()
    level = 0
    stack = [[]]
    need_bracket = False
    affecting_use = set()

    def flag(conditional):
        if conditional[0] == "!":
            flag = conditional[1:-1]
        else:
            flag = conditional[:-1]

        if useflag_re.match(flag) is None:
            raise InvalidDependString(
                _("invalid use flag '%s' in conditional '%s'") % (flag, conditional)
            )

        return flag

    for token in mysplit:
        if token == "(":
            need_bracket = False
            stack.append([])
            level += 1
        elif token == ")":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
            if level > 0:
                level -= 1
                l = stack.pop()
                is_single = len(l) == 1 or (
                    len(l) == 2 and (l[0] == "||" or l[0][-1] == "?")
                )

                def ends_in_any_of_dep(k):
                    return k >= 0 and stack[k] and stack[k][-1] == "||"

                def ends_in_operator(k):
                    return (
                        k >= 0
                        and stack[k]
                        and (stack[k][-1] == "||" or stack[k][-1][-1] == "?")
                    )

                def special_append():
                    """
                    Use extend instead of append if possible. This kills all redundant brackets.
                    """
                    if is_single and (
                        not stack[level] or not stack[level][-1][-1] == "?"
                    ):
                        if len(l) == 1 and isinstance(l[0], list):
                            # l = [[...]]
                            stack[level].extend(l[0])
                        else:
                            stack[level].extend(l)
                    else:
                        stack[level].append(l)

                if l:
                    if not ends_in_any_of_dep(level - 1) and not ends_in_operator(
                        level
                    ):
                        # Optimize: ( ( ... ) ) -> ( ... ). Make sure there is no '||' hanging around.
                        stack[level].extend(l)
                    elif not stack[level]:
                        # An '||' in the level above forces us to keep to brackets.
                        special_append()
                    elif len(l) == 1 and ends_in_any_of_dep(level):
                        # Optimize: || ( A ) -> A
                        stack[level].pop()
                        special_append()
                    elif (
                        len(l) == 2
                        and (l[0] == "||" or l[0][-1] == "?")
                        and stack[level][-1] in (l[0], "||")
                    ):
                        # Optimize: 	|| ( || ( ... ) ) -> || ( ... )
                        # 			foo? ( foo? ( ... ) ) -> foo? ( ... )
                        # 			|| ( foo? ( ... ) ) -> foo? ( ... )
                        stack[level].pop()
                        special_append()
                        if l[0][-1] == "?":
                            affecting_use.add(flag(l[0]))
                    else:
                        if stack[level] and stack[level][-1][-1] == "?":
                            affecting_use.add(flag(stack[level][-1]))
                        special_append()
                else:
                    if stack[level] and (
                        stack[level][-1] == "||" or stack[level][-1][-1] == "?"
                    ):
                        stack[level].pop()
            else:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
        elif token == "||":
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)
            need_bracket = True
            stack[level].append(token)
        else:
            if need_bracket:
                raise InvalidDependString(_("malformed syntax: '%s'") % mystr)

            if token[-1] == "?":
                need_bracket = True
                stack[level].append(token)
            elif token == atom:
                stack[level].append(token)

    if level != 0 or need_bracket:
        raise InvalidDependString(_("malformed syntax: '%s'") % mystr)

    return affecting_use
