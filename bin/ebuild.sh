#!/usr/bin/env bash
# Copyright 1999-2025 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

# Have the execution trace include the basename of the source file, the line
# number and the name of the function, if any.
PS4='+${BASH_SOURCE[0]##*/}:$LINENO:${FUNCNAME-}: '

# Discard any aliases that the file specified by BASH_ENV may have defined.
unalias -a

# Make sure this isn't exported to scripts we execute.
unset -v BASH_COMPAT
declare -F ___in_portage_iuse >/dev/null && export -n -f ___in_portage_iuse

# Define an array to act as a key-value store that need not be known to
# subprocesses of bash, nor be saved by the __save_ebuild_env() function,
# thereby discouraging the proliferation of variables in the global scope.
declare -A ___state=()

source "${PORTAGE_BIN_PATH:?}/isolated-functions.sh" || exit

__check_bash_version() {
	local IFS

	# Portage uses features that are only available in >=bash-5.3.
	if (( BASH_VERSINFO[0] < 5
		|| (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] < 3) ))
	then
		IFS=.
		die "Portage requires >=bash-5.3 but only ${BASH_VERSINFO[*]:0:2} was found"
	fi

	# Based on the value of EAPI, activate a shell compatibility level. The
	# BASH_COMPAT variable must never be exported, otherwise it will affect
	# all bash scripts executed as subprocesses. The following documents
	# explain which level each EAPI requires and the behaviour of each
	# available compatibility level.
	#
	# https://projects.gentoo.org/pms/8/pms.html#x1-580006
	# https://www.gnu.org/software/bash/manual/html_node/Shell-Compatibility-Mode.html
	if ___eapi_uses_bash_3_2; then
		BASH_COMPAT=3.2
	elif ___eapi_uses_bash_4_2; then
		BASH_COMPAT=4.2
	elif ___eapi_uses_bash_5_0; then
		BASH_COMPAT=5.0
	elif ___eapi_uses_bash_5_3; then
		BASH_COMPAT=5.3
	fi

	# The "patsub_replacement" and "globskipdots" options were introduced
	# by bash-5.2. Both are default-enabled and change the behaviour of
	# bash in a manner that is backwards-incompatible. Setting BASH_COMPAT
	# has no effect on either option. Hence, ensure that both are disabled
	# until such time as a future EAPI not only requires >=5.2, but also
	# mandates that the options be enabled.
	#
	# https://bugs.gentoo.org/881383
	# https://bugs.gentoo.org/907061
	# https://bugs.gentoo.org/946193
	# https://bugs.gentoo.org/946179
	shopt -u patsub_replacement globskipdots
}
__check_bash_version

if [[ ${EBUILD_PHASE} != depend ]] ; then
	source "${PORTAGE_BIN_PATH}/phase-functions.sh" || die
	source "${PORTAGE_BIN_PATH}/save-ebuild-env.sh" || die
	source "${PORTAGE_BIN_PATH}/phase-helpers.sh" || die
	source "${PORTAGE_BIN_PATH}/bashrc-functions.sh" || die
else
	# These dummy functions are for things that are likely to be called
	# in global scope, even though they are completely useless during
	# the "depend" phase.
	funcs="diropts docompress dostrip exeopts get_KV insopts
		KV_major KV_micro KV_minor KV_to_int
		libopts register_die_hook register_success_hook
		__strip_duplicate_slashes
		use useq usev use_with use_enable"
	___eapi_has_usex && funcs+=" usex"
	___eapi_has_in_iuse && funcs+=" in_iuse"
	___eapi_has_get_libdir && funcs+=" get_libdir"
	# These functions die because calls to them during the "depend" phase
	# are considered to be severe QA violations.
	funcs+=" best_version has_version portageq"
	for x in ${funcs} ; do
		eval "${x} () { die \"\${FUNCNAME}() calls are not allowed in global scope\"; }"
	done
	unset -v funcs x

	# prevent the shell from finding external executables
	# note: we can't use empty because it implies current directory
	_PORTAGE_ORIG_PATH=${PATH}
	export PATH=/dev/null
	command_not_found_handle() {
		die "External commands disallowed while sourcing ebuild: ${*}"
	}

	pre_source_sandbox() {
		export SANDBOX_ON=1
		# DENY seems to take priority over READ+WRITE so don't use it.
		#export SANDBOX_DENY="/"
		export SANDBOX_PREDICT=""
		export SANDBOX_READ="${EBUILD}:${BASH_SOURCE[1]}:${SANDBOX_LOG}"
		export SANDBOX_WRITE="${SANDBOX_LOG}:/dev/null"
		[[ ${PORTAGE_DEBUG} != 1 ]] || export SANDBOX_DEBUG=1

		# We need inherit to work.
		local repo_location
		for repo_location in "${PORTAGE_ECLASS_LOCATIONS[@]}"; do
			local potential_location="${repo_location}/eclass"
			if [[ -d ${potential_location} ]]; then
				SANDBOX_READ+=":${potential_location}"
			fi
		done

		# Give a nicer error message in case someone is confused.
		adddeny() { die "External commands disallowed while sourcing ebuild: ${FUNCNAME}" ; }
		addpredict() { die "External commands disallowed while sourcing ebuild: ${FUNCNAME}" ; }
		addread() { die "External commands disallowed while sourcing ebuild: ${FUNCNAME}" ; }
		addwrite() { die "External commands disallowed while sourcing ebuild: ${FUNCNAME}" ; }

		# Disallow any tampering.
		readonly SANDBOX_{ALLOW,ACTIVE,DENY,DEBUG,ON,PREDICT,READ,WRITE}
	}
fi

# Don't use sandbox's BASH_ENV for new shells because it does
# 'source /etc/profile' which can interfere with the build
# environment by modifying our PATH.
unset -v BASH_ENV

# This is just a temporary workaround for portage-9999 users since
# earlier portage versions do not detect a version change in this case
# (9999 to 9999) and therefore they try execute an incompatible version of
# ebuild.sh during the upgrade.
export PORTAGE_BZIP2_COMMAND=${PORTAGE_BZIP2_COMMAND:-bzip2}

# These two functions wrap sourcing and calling respectively.  At present they
# perform a qa check to make sure eclasses and ebuilds and profiles don't mess
# with shell opts (shopts).  Ebuilds/eclasses changing shopts should reset them 
# when they are done.

__qa_source() {
	local bashopts="${BASHOPTS:?}" OLDIFS="${IFS}"
	local retval
	source "$@"
	retval=$?
	set +e
	[[ "${BASHOPTS}" != "${bashopts}" ]] &&
		eqawarn "QA Notice: Global shell options changed and were not restored while sourcing '$*'"
	[[ "${IFS}" != "${OLDIFS}" ]] &&
		eqawarn "QA Notice: Global IFS changed and was not restored while sourcing '$*'"
	return ${retval}
}

__qa_call() {
	local bashopts="${BASHOPTS:?}" OLDIFS="${IFS}"
	local retval
	"$@"
	retval=$?
	set +e
	[[ "${BASHOPTS}" != "${bashopts}" ]] &&
		eqawarn "QA Notice: Global shell options changed and were not restored while calling '$*'"
	[[ "${IFS}" != "${OLDIFS}" ]] &&
		eqawarn "QA Notice: Global IFS changed and was not restored while calling '$*'"
	return ${retval}
}

EBUILD_SH_ARGS="$*"

shift $#

# Unset some variables that break things.
unset -v BZIP BZIP2 CDPATH GLOBIGNORE GREP_COLOR GREP_OPTIONS GZIP
if ___eapi_has_ENV_UNSET; then
	set -o noglob
	# shellcheck disable=2086
	unset -v -- ${ENV_UNSET}
	set +o noglob
fi

[[ ${PORTAGE_QUIET} != "" ]] && export PORTAGE_QUIET

# sandbox support functions; defined prior to profile.bashrc srcing, since the profile might need to add a default exception (e.g. /usr/lib64/conftest)
__sb_append_var() {
	local _v=$1 ; shift
	local var="SANDBOX_${_v}"
	[[ $# -eq 1 ]] || die "Usage: add${_v,,} <path>"
	[[ ${1} == *:* ]] && die "add${_v,,} argument must not contain a colon"
	export ${var}="${!var:+${!var}:}$1"
}
# bash-4 version:
# local var="SANDBOX_${1^^}"
# addread() { __sb_append_var ${0#add} "$@" ; }
addread()    { __sb_append_var READ    "$@" ; }
addwrite()   { __sb_append_var WRITE   "$@" ; }
adddeny()    { __sb_append_var DENY    "$@" ; }
addpredict() { __sb_append_var PREDICT "$@" ; }

addread /
addread "${PORTAGE_TMPDIR}/portage"
addwrite "${PORTAGE_TMPDIR}/portage"
[[ -n ${PORTAGE_GPG_DIR} ]] && addpredict "${PORTAGE_GPG_DIR}"

# Avoid sandbox violations in temporary directories.
if [[ -w ${T} ]] ; then
	export TEMP=${T}
	export TMP=${T}
	export TMPDIR=${T}
elif [[ ${SANDBOX_ON} = 1 ]] ; then
	for x in TEMP TMP TMPDIR ; do
		[[ -n ${!x} ]] && addwrite "${!x}"
	done
	unset -v x
fi

# The sandbox is disabled by default except when overridden in the relevant stages
export SANDBOX_ON=0

# Ensure that ${PWD} is sane whenever possible, to protect against
# exploitation of insecure search path for python -c in ebuilds.
# See bug #239560, bug #469338, and bug #595028.
# EAPI 8 requires us to use an empty directory here.
if [[ -d ${PORTAGE_BUILDDIR}/empty ]]; then
	cd "${PORTAGE_BUILDDIR}/empty" || die
else
	cd "${PORTAGE_PYM_PATH}" || \
		die "PORTAGE_PYM_PATH does not exist: '${PORTAGE_PYM_PATH}'"
fi

# If no perms are specified, dirs/files will have decent defaults
# (not secretive, but not stupid)
umask 022

# Sources all eclasses in parameters
inherit() {
	if (( ___state[eclass-depth]++ > 0 )); then
		debug-print "*** Multiple Inheritance (Level: ${___state[eclass-depth]})"

		# This call is nested within another, so the following variables
		# are still the locals of the enclosing inherit() call.
		if [[ -n ${ECLASS} && -n ${!__export_funcs_var} ]] ; then
			eqawarn "QA Notice: EXPORT_FUNCTIONS is called before inherit in ${ECLASS}.eclass."
			eqawarn "For compatibility with PMS and to avoid breakage with Pkgcore, only call"
			eqawarn "EXPORT_FUNCTIONS after inherit(s). Portage behavior may change in future."
		fi
	fi

	local -x ECLASS
	local __export_funcs_var
	local repo_location
	local location
	local potential_location
	local x
	local B_IUSE
	local B_IUSE_RUNTIME
	local B_REQUIRED_USE
	local B_DEPEND
	local B_RDEPEND
	local B_PDEPEND
	local B_BDEPEND
	local B_IDEPEND
	local B_MASKED_USE
	local B_PROPERTIES
	local B_RESTRICT
	while [[ "${1}" ]]; do
		location=""
		potential_location=""

		ECLASS="${1##*/}"
		__export_funcs_var=__export_functions_${___state[eclass-depth]}
		unset -v "${__export_funcs_var}"

		if (( ! ___state[in-qa-check] )) \
			&& [[ ${EBUILD_PHASE} != @(depend|nofetch|*rm) && ${EMERGE_FROM} != binary ]]
		then
			# This is disabled in the *rm phases because they frequently give
			# false alarms due to INHERITED in /var/db/pkg being outdated
			# in comparison to the eclasses from the ebuild repository. It's
			# disabled for nofetch, since that can be called by repoman and
			# that triggers bug #407449 due to repoman not exporting
			# non-essential variables such as INHERITED.
			if ! contains_word "${ECLASS}" "${INHERITED} ${___state[cached-inherited]}"; then
				eqawarn "QA Notice: Eclass '${ECLASS}' inherited illegally in ${CATEGORY}/${PF} ${EBUILD_PHASE}"
			fi
		fi

		for repo_location in "${PORTAGE_ECLASS_LOCATIONS[@]}"; do
			potential_location="${repo_location}/eclass/${ECLASS}.eclass"
			if [[ -f ${potential_location} ]]; then
				location="${potential_location}"
				break
			fi
		done
		debug-print "inherit: ${1} -> ${location}"
		[[ -z ${location} ]] && die "${1}.eclass could not be found by inherit()"

		# Inherits in QA checks can't handle metadata assignments
		if (( ! ___state[in-qa-check] )); then
			# We need to back up the values of *DEPEND to B_*DEPEND
			# (if set).. and then restore them after the inherit call.

			# Retain the old data and restore it later.
			unset -v B_IUSE B_IUSE_RUNTIME B_REQUIRED_USE B_DEPEND B_RDEPEND
			unset -v B_PDEPEND B_BDEPEND B_IDEPEND B_PROPERTIES B_RESTRICT
			unset -v B_MASKED_USE
			[[ -v IUSE         ]] && B_IUSE="${IUSE}"
			[[ -v IUSE_RUNTIME ]] && B_IUSE_RUNTIME="${IUSE_RUNTIME}"
			[[ -v REQUIRED_USE ]] && B_REQUIRED_USE="${REQUIRED_USE}"
			[[ -v DEPEND       ]] && B_DEPEND="${DEPEND}"
			[[ -v RDEPEND      ]] && B_RDEPEND="${RDEPEND}"
			[[ -v PDEPEND      ]] && B_PDEPEND="${PDEPEND}"
			[[ -v BDEPEND      ]] && B_BDEPEND="${BDEPEND}"
			[[ -v IDEPEND      ]] && B_IDEPEND="${IDEPEND}"
			[[ -v MASKED_USE   ]] && B_MASKED_USE="${MASKED_USE}"
			unset -v IUSE IUSE_RUNTIME REQUIRED_USE DEPEND RDEPEND PDEPEND
			unset -v BDEPEND IDEPEND MASKED_USE

			if ___eapi_accumulates_PROPERTIES; then
				[[ -v PROPERTIES ]] && B_PROPERTIES=${PROPERTIES}
				unset -v PROPERTIES
			fi
			if ___eapi_accumulates_RESTRICT; then
				[[ -v RESTRICT ]] && B_RESTRICT=${RESTRICT}
				unset -v RESTRICT
			fi
		fi

		__qa_source "${location}" || die "died sourcing ${location} in inherit()"

		if (( ! ___state[in-qa-check] )); then
			# If each var has a value, append it to the global variable E_* to
			# be applied after everything is finished. New incremental behavior.
			[[ -v IUSE         ]] && E_IUSE+="${E_IUSE:+ }${IUSE}"
			[[ -v IUSE_RUNTIME ]] && E_IUSE_RUNTIME+="${E_IUSE_RUNTIME:+ }${IUSE_RUNTIME}"
			[[ -v REQUIRED_USE ]] && E_REQUIRED_USE+="${E_REQUIRED_USE:+ }${REQUIRED_USE}"
			[[ -v DEPEND       ]] && E_DEPEND+="${E_DEPEND:+ }${DEPEND}"
			[[ -v RDEPEND      ]] && E_RDEPEND+="${E_RDEPEND:+ }${RDEPEND}"
			[[ -v PDEPEND      ]] && E_PDEPEND+="${E_PDEPEND:+ }${PDEPEND}"
			[[ -v BDEPEND      ]] && E_BDEPEND+="${E_BDEPEND:+ }${BDEPEND}"
			[[ -v IDEPEND      ]] && E_IDEPEND+="${E_IDEPEND:+ }${IDEPEND}"
			[[ -v MASKED_USE   ]] && E_MASKED_USE+="${E_MASKED_USE:+ }${MASKED_USE}"

			[[ -v B_IUSE ]] && IUSE="${B_IUSE}"
			[[ -v B_IUSE ]] || unset -v IUSE

			[[ -v B_IUSE_RUNTIME ]] && IUSE_RUNTIME="${B_IUSE_RUNTIME}"
			[[ -v B_IUSE_RUNTIME ]] || unset -v IUSE_RUNTIME

			[[ -v B_REQUIRED_USE ]] && REQUIRED_USE="${B_REQUIRED_USE}"
			[[ -v B_REQUIRED_USE ]] || unset -v REQUIRED_USE

			[[ -v B_DEPEND ]] && DEPEND="${B_DEPEND}"
			[[ -v B_DEPEND ]] || unset -v DEPEND

			[[ -v B_RDEPEND ]] && RDEPEND="${B_RDEPEND}"
			[[ -v B_RDEPEND ]] || unset -v RDEPEND

			[[ -v B_PDEPEND ]] && PDEPEND="${B_PDEPEND}"
			[[ -v B_PDEPEND ]] || unset -v PDEPEND

			[[ -v B_BDEPEND ]] && BDEPEND="${B_BDEPEND}"
			[[ -v B_BDEPEND ]] || unset -v BDEPEND

			[[ -v B_IDEPEND ]] && IDEPEND="${B_IDEPEND}"
			[[ -v B_IDEPEND ]] || unset -v IDEPEND

			[[ -v B_MASKED_USE ]] && MASKED_USE="${B_MASKED_USE}"
			[[ -v B_MASKED_USE ]] || unset -v MASKED_USE

			if ___eapi_accumulates_PROPERTIES; then
				[[ -v PROPERTIES ]] &&
					E_PROPERTIES+=${E_PROPERTIES:+ }${PROPERTIES}
				[[ -v B_PROPERTIES ]] &&
					PROPERTIES=${B_PROPERTIES}
				[[ -v B_PROPERTIES ]] ||
					unset -v PROPERTIES
			fi
			if ___eapi_accumulates_RESTRICT; then
				[[ -v RESTRICT ]] &&
					E_RESTRICT+=${E_RESTRICT:+ }${RESTRICT}
				[[ -v B_RESTRICT ]] &&
					RESTRICT=${B_RESTRICT}
				[[ -v B_RESTRICT ]] ||
					unset -v RESTRICT
			fi

			if [[ -n ${!__export_funcs_var} ]] ; then
				for x in ${!__export_funcs_var} ; do
					debug-print "EXPORT_FUNCTIONS: ${x} -> ${ECLASS}_${x}"
					declare -F "${ECLASS}_${x}" >/dev/null || \
						die "EXPORT_FUNCTIONS: ${ECLASS}_${x} is not defined"
					eval "$x() { ${ECLASS}_${x} \"\$@\" ; }" > /dev/null
				done
			fi
			unset -v "${__export_funcs_var}"

			if ! contains_word "$1" "${INHERITED}"; then
				export INHERITED+=" $1"
			fi
			if (( ___state[eclass-depth] == 1 )); then
				export PORTAGE_EXPLICIT_INHERIT+=" $1"
			fi
		fi

		shift
	done
	(( ___state[eclass-depth]-- ))
	return 0
}

# Exports stub functions that call the eclass's functions, thereby making them default.
# For example, if ECLASS="base" and you call "EXPORT_FUNCTIONS src_unpack", the following
# code will be eval'd:
# src_unpack() { base_src_unpack; }
EXPORT_FUNCTIONS() {
	if [[ -z "${ECLASS}" ]]; then
		die "EXPORT_FUNCTIONS without a defined ECLASS"
	fi
	eval ${__export_funcs_var}+=\" $*\"
}

# @FUNCTION: __source_all_bashrcs
# @DESCRIPTION:
# Source a relevant bashrc files and perform other miscellaneous
# environment initialization when appropriate.
#
# If EAPI is set then define functions provided by the current EAPI:
#
#  * default_* aliases for the current EAPI phase functions
#  * A "default" function which is an alias for the default phase
#    function for the current phase.
#
__source_all_bashrcs() {
	if (( ___state[bashrcs-sourced]++ )); then
		return
	fi

	local x
	if [[ ${EBUILD_PHASE} != depend ]] ; then
		# Source the existing profile.bashrcs.
		while read -r x; do
			__try_source "${x}"
		done <<<"${PORTAGE_BASHRC_FILES}"
	fi

	# The user's bashrc is the ONLY non-Portage bit of code
	# that can change shopts without a QA violation.
	__try_source --no-qa "${PORTAGE_BASHRC}"

	if [[ ${EBUILD_PHASE} != depend ]] ; then
		__source_env_files --no-qa "${PM_EBUILD_HOOK_DIR}"
	fi

	# Any of the files sourced above may have enabled alias expansion.
	# Disable it so that it cannot interfere with code read hereafter.
	shopt -u expand_aliases
}

# @FUNCTION: __source_env_files
# @USAGE: [--no-qa] <ENV_DIRECTORY>
# @DESCRIPTION:
# Source the files relevant to the current package from the given path.
# If --no-qa is specified, use source instead of __qa_source to source the
# files.
__source_env_files() {
	local argument=()
	if [[ ${1} == --no-qa ]]; then
		argument=( --no-qa )
		shift
	fi

	local x
	for x in "${1}"/${CATEGORY}/{${PN},${PN}:${SLOT%/*},${P},${PF}}; do
		__try_source "${argument[@]}" "${x}"
	done
}

# @FUNCTION: __try_source
# @USAGE: [--no-qa] <FILE>
# @DESCRIPTION:
# If the path given as argument exists, source the file while preserving
# $-.
# If --no-qa is specified, source the file with source instead of __qa_source.
__try_source() {
	local qa=true
	if [[ ${1} == --no-qa ]]; then
		qa=false
		shift
	fi

	if [[ -r ${1} && -f ${1} ]]; then
		local debug_on=false

		if [[ ${PORTAGE_DEBUG} == 1 ]] && [[ $- != *x* ]]; then
			debug_on=true
		fi

		${debug_on} && set -o xtrace
		# If $- contains x, then tracing has already been enabled
		# elsewhere for some reason. We preserve its state so as
		# not to interfere.
		if ! ${qa} ; then
			source "${1}"
		else
			__qa_source "${1}"
		fi
		${debug_on} && set +o xtrace
	fi
}
# === === === === === === === === === === === === === === === === === ===
# === === === === === functions end, main part begins === === === === ===
# === === === === === === === === === === === === === === === === === ===

export SANDBOX_ON="1"
export S=${WORKDIR}/${P}

if [[ ${EBUILD_PHASE} == depend ]] ; then
	QA_INTERCEPTORS="awk bash cc egrep equery fgrep g++
		gawk gcc grep javac java-config nawk perl
		pkg-config python python-config sed"
elif [[ ${EBUILD_PHASE} == clean* ]] ; then
	unset -v QA_INTERCEPTORS
else
	QA_INTERCEPTORS="autoconf automake aclocal libtoolize"
fi

# Level the QA interceptors if we're in depend
if [[ -n ${QA_INTERCEPTORS} ]] ; then
	# shellcheck disable=SC2086
	for BIN in ${QA_INTERCEPTORS}; do
		if ! BIN_PATH=${ type -P -- "${BIN}"; }; then
			BODY="echo \"*** missing command: ${BIN}\" >&2; return 127"
		else
			BODY="${BIN_PATH} \"\$@\"; return \$?"
		fi
		if [[ ${EBUILD_PHASE} == depend ]] ; then
			FUNC_SRC="${BIN} () {
				if (( ___state[eclass-depth] > 0 )); then
					eqawarn \"QA Notice: '${BIN}' called in global scope: eclass \${ECLASS}\"
				else
					eqawarn \"QA Notice: '${BIN}' called in global scope: \${CATEGORY}/\${PF}\"
				fi
			${BODY}
			}"
		elif [[ ${BIN} == @(autoconf|automake|aclocal|libtoolize) ]]; then
			FUNC_SRC="${BIN} () {
				case \${FUNCNAME[1]} in
					eautoreconf           |\\
					eaclocal              |\\
					_elibtoolize          |\\
					eautoheader           |\\
					eautoconf             |\\
					eautomake             |\\
					autotools_run_tool    |\\
					autotools_check_macro |\\
					autotools_get_subdirs |\\
					autotools_get_auxdir  )
					;;
				*)
					eqawarn \"QA Notice: '${BIN}' called by \${FUNCNAME[1]}: \${CATEGORY}/\${PF}\"
					eqawarn \"Use autotools.eclass instead of calling '${BIN}' directly.\"
				esac
			${BODY}
			}"
		else
			FUNC_SRC="${BIN} () {
				eqawarn \"QA Notice: '${BIN}' called by \${FUNCNAME[1]}: \${CATEGORY}/\${PF}\"
			${BODY}
			}"
		fi
		eval "${FUNC_SRC}" || echo "error creating QA interceptor ${BIN}" >&2
	done
	unset -v BIN_PATH BIN BODY FUNC_SRC QA_INTERCEPTORS
fi

# Record the functions that are declared before the saved environment, the
# bashrc files, the ebuild and its eclasses are sourced, so that the
# __save_ebuild_env() function can avoid saving them.
if [[ ${EBUILD_PHASE} != depend ]]; then
	___state[initial-functions]=${ declare -F; }
fi

# Subshell/helper die support (must export for the die helper).
export EBUILD_MASTER_PID=${BASHPID}
trap 'exit 1' SIGTERM

if [[ ${EBUILD_PHASE} != @(clean|cleanrm|depend) ]] && ! [[ ${EBUILD_PHASE} == setup && ${EMERGE_FROM} == ebuild ]] && [[ -f ${T}/environment ]]
then
	# The environment may have been extracted from environment.bz2 or
	# may have come from another version of ebuild.sh or something.
	# In any case, preprocess it to prevent any potential interference.
	# NOTE: export ${FOO}=... requires quoting, unlike normal exports
	__preprocess_ebuild_env || die "error processing environment"

	# Colon separated SANDBOX_* variables need to be cumulative.
	for x in SANDBOX_DENY SANDBOX_READ SANDBOX_PREDICT SANDBOX_WRITE ; do
		export PORTAGE_${x}="${!x}"
	done
	PORTAGE_SANDBOX_ON=${SANDBOX_ON}
	export SANDBOX_ON=1

	source "${T}"/environment || die "error sourcing environment"

	# We have to temporarily disable sandbox since the
	# SANDBOX_{DENY,READ,PREDICT,WRITE} values we've just loaded
	# may be unusable (triggering in spurious sandbox violations)
	# until we've merged them with our current values.
	export SANDBOX_ON=0
	declare -A seen
	for x in SANDBOX_DENY SANDBOX_PREDICT SANDBOX_READ SANDBOX_WRITE; do
		___y=PORTAGE_${x}
		___val=
		seen=()
		while IFS= read -rd : path; do
			if [[ ${path} && ! ${seen[$path]} ]]; then
				___val+=${___val:+:}${path}
				seen[$path]=1
			fi
		done <<<"${!___y}:${!x}:"
		export "${x}=${___val}"
		unset -v "${___y}"
	done

	unset -v path seen x ___y ___val
	export SANDBOX_ON=${PORTAGE_SANDBOX_ON}
	unset -v PORTAGE_SANDBOX_ON
	[[ -n ${EAPI} ]] || EAPI=0
fi

# Convert PORTAGE_ECLASS_LOCATIONS to an array. The initial value comes quoted
# in a manner suitable for evaluation by the shell, hence the use of eval.
eval "PORTAGE_ECLASS_LOCATIONS=( ${PORTAGE_ECLASS_LOCATIONS} )"

# Source the ebuild every time for FEATURES=noauto, so that ebuild
# modifications take effect immediately.
if [[ ${EBUILD_PHASE} != clean?(rm) ]]; then
	if [[ ${EBUILD_PHASE} = setup && ${EMERGE_FROM} = ebuild ]] \
		|| [[ ${EBUILD_PHASE} = depend ]] \
		|| [[ ! -f ${T}/environment ]] \
		|| [[ -f ${PORTAGE_BUILDDIR}/.ebuild_changed ]] \
		|| contains_word noauto "${FEATURES}"
	then
		__source_all_bashrcs

		# When EBUILD_PHASE != depend, INHERITED comes pre-initialized
		# from cache. In order to make INHERITED content independent of
		# EBUILD_PHASE during inherit() calls, we unset INHERITED after
		# we make a backup copy for QA checks.
		___state[cached-inherited]=${INHERITED}

		# Catch failed globbing attempts in case ebuild writer forgot to
		# escape '*' or likes.
		# Note: this needs to be done before unsetting EAPI.
		if ___eapi_enables_global_failglob; then
			shopt -s failglob
		fi

		# *DEPEND and IUSE will be set during the sourcing of the ebuild.
		# In order to ensure correct interaction between ebuilds and
		# eclasses, they need to be unset before this process of
		# interaction begins.
		unset -v EAPI DEPEND RDEPEND PDEPEND BDEPEND IDEPEND PROPERTIES RESTRICT
		unset -v INHERITED IUSE REQUIRED_USE ECLASS E_IUSE E_REQUIRED_USE
		unset -v E_DEPEND E_RDEPEND E_PDEPEND E_BDEPEND E_IDEPEND E_PROPERTIES
		unset -v E_RESTRICT PROVIDES_EXCLUDE REQUIRES_EXCLUDE
		unset -v MASKED_USE E_MASKED_USE IUSE_RUNTIME E_IUSE_RUNTIME
		unset -v PORTAGE_EXPLICIT_INHERIT

		# We can't unset these post-sourcing because of `readonly`
		# as we don't want the sourced ebuild to be able to modify
		# the SANDBOX_* vars, but it's okay as the process shouldn't
		# need to do anything interesting post-sourcing anyway.
		[[ ${EBUILD_PHASE} = depend ]] && pre_source_sandbox

		if [[ ${PORTAGE_DEBUG} != 1 || $- == *x* ]] ; then
			source "${EBUILD}" || die "error sourcing ebuild"
		else
			set -o xtrace
			source "${EBUILD}" || die "error sourcing ebuild"
			set +o xtrace
		fi

		# Reset IFS, in case it was poisoned by sourcing the ebuild.
		IFS=$' \t\n'

		[[ -s ${SANDBOX_LOG} ]] && die "Sandbox violations found, exiting"

		if ___eapi_enables_global_failglob; then
			shopt -u failglob
		fi

		[[ -v EAPI ]] || EAPI=0

		# export EAPI for helpers (especially since we unset it above)
		export EAPI

		if ___eapi_uses_RDEPEND_as_DEPEND; then
			export RDEPEND=${RDEPEND-${DEPEND}}
			debug-print "RDEPEND: not set... Setting to: ${DEPEND}"
		fi

		# Add in dependency info from eclasses
		IUSE+="${IUSE:+ }${E_IUSE}"
		IUSE_RUNTIME+="${IUSE_RUNTIME:+ }${E_IUSE_RUNTIME}"
		DEPEND+="${DEPEND:+ }${E_DEPEND}"
		RDEPEND+="${RDEPEND:+ }${E_RDEPEND}"
		PDEPEND+="${PDEPEND:+ }${E_PDEPEND}"
		BDEPEND+="${BDEPEND:+ }${E_BDEPEND}"
		IDEPEND+="${IDEPEND:+ }${E_IDEPEND}"
		REQUIRED_USE+="${REQUIRED_USE:+ }${E_REQUIRED_USE}"
		MASKED_USE+="${MASKED_USE:+ }${E_MASKED_USE}"

		if ___eapi_accumulates_PROPERTIES; then
			PROPERTIES+=${PROPERTIES:+ }${E_PROPERTIES}
		fi
		if ___eapi_accumulates_RESTRICT; then
			RESTRICT+=${RESTRICT:+ }${E_RESTRICT}
		fi

		unset -v ECLASS E_IUSE E_REQUIRED_USE E_DEPEND E_RDEPEND E_PDEPEND
		unset -v E_BDEPEND E_PROPERTIES E_RESTRICT '___state[cached-inherited]'
		unset -v E_MASKED_USE E_IUSE_RUNTIME

		if [[ "${EBUILD_PHASE}" != "depend" ]] ; then
			PROPERTIES=${PORTAGE_PROPERTIES}
			RESTRICT=${PORTAGE_RESTRICT}
			[[ -e ${PORTAGE_BUILDDIR}/.ebuild_changed ]] && rm "${PORTAGE_BUILDDIR}/.ebuild_changed"
		fi

		# Ordered by name, disregarding the pkg_ and src_ prefixes, just
		# as DEFINED_PHASES is. The indices are written out so that the
		# phases removed below can be identified at a glance.
		___valid_phases=(
			[0]=src_compile
			[1]=pkg_config
			[2]=src_configure
			[3]=pkg_info
			[4]=src_install
			[5]=pkg_nofetch
			[6]=pkg_postinst
			[7]=pkg_postrm
			[8]=pkg_preinst
			[9]=src_prepare
			[10]=pkg_prerm
			[11]=pkg_pretend
			[12]=pkg_setup
			[13]=src_test
			[14]=src_unpack
		)
		case ${EAPI} in
			0|1)
				unset -v '___valid_phases['{2,9,11}']'
				;;
			2|3)
				unset -v '___valid_phases[11]'
		esac

		DEFINED_PHASES=
		for ___phase in "${___valid_phases[@]}"; do
			if declare -F "${___phase}" >/dev/null; then
				DEFINED_PHASES+=" ${___phase#???_}"
			fi
		done

		# A <hyphen-minus> denotes that no phases are defined, whereas
		# the null string would denote that the phases are not known.
		if [[ ! ${DEFINED_PHASES} ]]; then
			DEFINED_PHASES=-
		fi

		if [[ ${EBUILD_PHASE} != depend ]] ; then

			if contains_word distcc "${FEATURES}"; then
				[[ -n ${DISTCC_LOG} ]] && addwrite "${DISTCC_LOG%/*}"
			fi

			if contains_word ccache "${FEATURES}"; then
				if [[ -n ${CCACHE_DIR} ]] ; then
					addread "${CCACHE_DIR}"
					addwrite "${CCACHE_DIR}"
				fi

				[[ -n ${CCACHE_SIZE} ]] && ccache -M ${CCACHE_SIZE} &> /dev/null
			fi
		fi
	fi
fi

if contains_word nostrip "${FEATURES} ${PORTAGE_RESTRICT}" || contains_word strip "${PORTAGE_RESTRICT}"; then
	export DEBUGBUILD=1
fi

if [[ ${EBUILD_PHASE} = depend ]] ; then
	metadata_keys=(
		DEPEND RDEPEND SLOT SRC_URI RESTRICT HOMEPAGE LICENSE
		DESCRIPTION KEYWORDS INHERITED IUSE REQUIRED_USE PDEPEND BDEPEND
		EAPI PROPERTIES DEFINED_PHASES IDEPEND INHERIT MASKED_USE
		IUSE_RUNTIME
	)

	if ! ___eapi_has_BDEPEND; then
		unset -v BDEPEND
	fi
	if ! ___eapi_has_IDEPEND; then
		unset -v IDEPEND
	fi
	if ! ___eapi_has_MASKED_USE; then
		unset -v MASKED_USE
	fi
	if ! ___eapi_has_IUSE_RUNTIME; then
		unset -v IUSE_RUNTIME
	fi

	INHERIT=${PORTAGE_EXPLICIT_INHERIT}

	set -o noglob
	for key in "${metadata_keys[@]}"; do
		# The value is collapsed to a series of space-separated words.
		set -- ${!key}
		printf '%s=%s\n' "${key}" "$*" || ! break
	done >&"${PORTAGE_PIPE_FD}" || exit
	exec {PORTAGE_PIPE_FD}>&-
	set +o noglob

	[[ -s ${SANDBOX_LOG} ]] && die "Sandbox violations found, exiting"
else
	# Note: readonly variables interfere with __preprocess_ebuild_env(), so
	# declare them only after it has already run.
	declare -r "${portage_readonly_metadata[@]}" "${portage_readonly_vars[@]}"
	if ___eapi_has_prefix_vars; then
		declare -r ED EPREFIX EROOT
	fi

	if ___eapi_has_BROOT; then
		declare -r BROOT
	fi

	# If ${EBUILD_FORCE_TEST} == 1 and USE came from ${T}/environment
	# then it might not have USE=test like it's supposed to here.
	if [[ ${EBUILD_PHASE} == test ]] \
		&& [[ ${EBUILD_FORCE_TEST} == 1 ]] \
		&& ___in_portage_iuse test \
		&& ! contains_word test "${USE}"
	then
		export USE+=" test"
	fi
	declare -r USE

	if [[ -n ${EBUILD_SH_ARGS} ]] ; then
		(
			# Don't allow subprocesses to inherit the pipe which
			# emerge uses to monitor ebuild.sh.
			if [[ -n ${PORTAGE_PIPE_FD} ]] ; then
				exec {PORTAGE_PIPE_FD}>&-
				unset -v PORTAGE_PIPE_FD
			fi
			__ebuild_main ${EBUILD_SH_ARGS}
			exit 0
		)
		exit $?
	fi
fi

# Do not exit when ebuild.sh is sourced by other scripts.
true
