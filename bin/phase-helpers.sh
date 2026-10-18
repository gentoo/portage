#!/usr/bin/env bash
# Copyright 1999-2025 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2
# shellcheck disable=2128,2188

if ___eapi_has_legacy_desttree_vars; then
	export DESTTREE=/usr
	export INSDESTTREE=""
else
	export __E_DESTTREE=/usr
	export __E_INSDESTTREE=""
fi
export __E_EXEDESTTREE=""
export __E_DOCDESTTREE=""
export INSOPTIONS="-m0644"
export EXEOPTIONS="-m0755"
export LIBOPTIONS="-m0644"
export DIROPTIONS="-m0755"
export MOPREFIX=${PN}
# Do not compress files which are smaller than this (in bytes), bug #169260
export PORTAGE_DOCOMPRESS_SIZE_LIMIT="128"
declare -a PORTAGE_DOCOMPRESS=( /usr/share/{doc,info,man} )
declare -a PORTAGE_DOCOMPRESS_SKIP=( "/usr/share/doc/${PF}/html" )
declare -a PORTAGE_DOSTRIP=()
declare -a PORTAGE_DOSTRIP_SKIP=()

if ! contains_word strip "${PORTAGE_RESTRICT}"; then
        PORTAGE_DOSTRIP+=( / )
fi

assert() {
	local x pipestatus=( "${PIPESTATUS[@]}" )
	___eapi_has_assert || die "'${FUNCNAME}' banned in EAPI ${EAPI}"
	for x in "${pipestatus[@]}"; do
		[[ ${x} -eq 0 ]] || die "$@"
	done
}

into() {
	__set_desttree __E_DESTTREE "$1" || return
	if ___eapi_has_legacy_desttree_vars; then
		export DESTTREE=${__E_DESTTREE}
	fi
}

insinto() {
	__set_desttree __E_INSDESTTREE "$1" || return
	if ___eapi_has_legacy_desttree_vars; then
		export INSDESTTREE=${__E_INSDESTTREE}
	fi
}

exeinto() {
	__set_desttree __E_EXEDESTTREE "$1"
}

docinto() {
	__set_desttree __E_DOCDESTTREE "$1" "/usr/share/doc/${PF}"
}

# Sets a destination directory on behalf of into(), insinto(), exeinto() and
# docinto(). The first parameter shall be taken as the name of a variable to
# export, and the second as the pathname to assign to it. The third parameter,
# if specified, shall be taken as the parent directory. The directory shall be
# created within the image. Should that fail, the return value shall be
# non-zero. As a special case, / shall be assigned as an empty string and no
# directory created.
__set_desttree() {
	local name=$1 path=$2 prefix=$3

	if [[ ${path} == / ]]; then
		export -- "${name}="
		return
	fi

	export -- "${name}=${path}"
	if ! ___eapi_has_prefix_vars; then
		local ED=${D}
	fi
	path=${ED%/}${prefix}/${path#/}
	if [[ ! -d ${path} ]] && ! install -d "${path}"; then
		__helpers_die "${FUNCNAME[1]} failed"
		return 1
	fi
}

# Assigns to REPLY a space-separated argument list for install(1). Rejects -s,
# --strip and options lacking a required option-argument. Where a custom root
# is in effect, replaces user and group names with their numeric IDs, as
# determined from the passwd and group files of that root.
#
# No attempt is made to accommodate abbreviated long options or to unpick
# clusters of short options, such as -poroot or -ps.
__join_install_opts() {
	local pwdb_path optarg owner name IFS n
	local -a opts

	pwdb_path=${| __get_pwdb_path; }

	while (( $# )); do
		name=
		n=1
		case $1 in
			-s|--strip)
				die "${FUNCNAME[1]}: the $1 option is not permitted"
				;;
			--)
				opts+=( "$@" )
				break
				;;
			# The option-argument may itself resemble an option.
			-m|-S|-t|--mode|--suffix|--target-directory|--strip-program)
				n=2
				;;
			-o|-g|--owner|--group)
				name=$1
				optarg=$2
				n=2
				;;
			-[og]?*)
				name=${1:0:2}
				optarg=${1:2}
				;;
			--owner=*|--group=*)
				name=${1%%=*}
				optarg=${1#*=}
				;;
		esac

		if (( $# < n )); then
			die "${FUNCNAME[1]}: the $1 option requires an option-argument"
		fi

		if [[ ! ${name} || ! ${pwdb_path} ]]; then
			opts+=( "${@:1:n}" )
			shift "${n}"
			continue
		fi

		if [[ ! ${optarg} || ${optarg} == *:* ]]; then
			die "${FUNCNAME[1]}: invalid option-argument for ${name}: ${optarg@Q}"
		fi

		# Like chown(1), __resolve_owner() interprets a lone name or ID
		# as that of a user unless preceded by a colon.
		owner=${optarg}
		if [[ ${name} == @(-g|--group) ]]; then
			owner=:${optarg}
		fi

		if ! owner=${| __resolve_owner "${owner}" "${pwdb_path}"; }; then
			die "${FUNCNAME[1]}: failed to resolve the option-argument of ${name}"
		fi

		opts+=( "${name}" "${owner#:}" )
		shift "${n}"
	done

	REPLY=${opts[*]}
}

insopts() {
	export INSOPTIONS=${| __join_install_opts "$@"; }
}

diropts() {
	export DIROPTIONS=${| __join_install_opts "$@"; }
}

exeopts() {
	export EXEOPTIONS=${| __join_install_opts "$@"; }
}

libopts() {
	if ! ___eapi_dolib_uses_libopts; then
		die "'${FUNCNAME}' has been banned for EAPI '${EAPI}'"
	else
		export LIBOPTIONS=${| __join_install_opts "$@"; }
	fi
}

docompress() {
	local -a REPLY

	___eapi_has_docompress || die "'${FUNCNAME}' not supported in this EAPI"

	if [[ $1 == -x ]]; then
		__unique_paths "${PORTAGE_DOCOMPRESS_SKIP[@]}" "${@:2}"
		PORTAGE_DOCOMPRESS_SKIP=( "${REPLY[@]}" )
	else
		__unique_paths "${PORTAGE_DOCOMPRESS[@]}" "$@"
		PORTAGE_DOCOMPRESS=( "${REPLY[@]}" )
	fi
}

dostrip() {
	local -a REPLY

	___eapi_has_dostrip || die "'${FUNCNAME}' not supported in this EAPI"

	if [[ $1 == -x ]]; then
		__unique_paths "${PORTAGE_DOSTRIP_SKIP[@]}" "${@:2}"
		PORTAGE_DOSTRIP_SKIP=( "${REPLY[@]}" )
	else
		__unique_paths "${PORTAGE_DOSTRIP[@]}" "$@"
		PORTAGE_DOSTRIP=( "${REPLY[@]}" )
	fi
}

# Normalises pathnames on behalf of docompress() and dostrip(). Each parameter
# shall be made to begin with a <slash>, and to contain no repeating or trailing
# <slash> characters. As a special case, / shall be left as is. The resulting
# pathnames shall be assigned to the REPLY array, having been de-duplicated.
__unique_paths() {
	local -A seen
	local path

	REPLY=()
	for path; do
		path=${| __strip_duplicate_slashes "/${path}"; }
		[[ ${path} == / ]] || path=${path%/}
		if [[ ! ${seen[$path]} ]]; then
			seen[$path]=1
			REPLY+=( "${path}" )
		fi
	done
}

useq() {
	___eapi_has_useq || die "'${FUNCNAME}' banned in EAPI ${EAPI}"

	eqawarn "QA Notice: The 'useq' function is deprecated (replaced by 'use')"
	use ${1}
}

usev() {
	local nargs=1
	___eapi_usev_has_false_arg && nargs=2
	[[ ${#} -gt ${nargs} ]] && die "usev takes at most ${nargs} arguments"

	if use ${1}; then
		printf '%s\n' "${2:-${1#!}}"
		return 0
	fi
	return 1
}

if ___eapi_has_usex; then
	usex() {
		if use "$1"; then
			printf '%s\n' "${2-yes}$4"
		else
			printf '%s\n' "${3-no}$5"
		fi
		return 0
	}
fi

use() {
	local invert u=$1

	# If we got something like '!flag', then invert the return value
	if [[ ${u} == !* ]] ; then
		u=${u:1}
		invert=1
	fi

	if [[ ${EBUILD_PHASE} = depend ]] ; then
		# TODO: Add a registration interface for eclasses to register
		# any number of phase hooks, so that global scope eclass
		# initialization can by migrated to phase hooks in new EAPIs.
		# Example: add_phase_hook before pkg_setup ${ECLASS}_pre_pkg_setup
		#if [[ ${EAPI} && ${EAPI} != [0123] ]]; then
		#	die "use() called during invalid phase: ${EBUILD_PHASE}"
		#fi
		true

	# Make sure we have this USE flag in IUSE, but exempt binary
	# packages for API consumers like Entropy which do not require
	# a full profile with IUSE_IMPLICIT and stuff (see bug #456830).
	elif declare -F ___in_portage_iuse >/dev/null &&
		[[ -n ${EBUILD_PHASE} && -n ${PORTAGE_INTERNAL_CALLER} ]] ; then
		if ! ___in_portage_iuse "${u}"; then
			if [[ ${EMERGE_FROM} != binary &&
				! ${EAPI} =~ ^(0|1|2|3|4)$ ]] ; then
				# This is only strict starting with EAPI 5, since implicit IUSE
				# is not well defined for earlier EAPIs (see bug #449708).
				die "USE Flag '${u}' not in IUSE for ${CATEGORY}/${PF}"
			fi

			eqawarn "QA Notice: USE Flag '${u}' not" \
				"in IUSE for ${CATEGORY}/${PF}"
		fi

		# Runtime-switchable flags can change without a
		# rebuild, so phase functions must not depend on them.
		if { ___eapi_has_IUSE_RUNTIME ||
				contains_word iuse-runtime "${FEATURES}"; } &&
			contains_word "${u}" "${IUSE_RUNTIME}"; then
			if [[ ${EMERGE_FROM} != binary &&
				${EBUILD_PHASE} != @(prerm|postrm|info|config) ]] ; then
				die "USE Flag '${u}' is listed in IUSE_RUNTIME but" \
					"referenced in ${EBUILD_PHASE} phase for ${CATEGORY}/${PF}"
			fi

			# pkg_prerm, pkg_postrm, pkg_info and pkg_config run from
			# the installed package, where dying would block its
			# removal, replacement, or inspection. Binary packages
			# only warn, like the IUSE check above.
			eqawarn "QA Notice: USE Flag '${u}' is listed in" \
				"IUSE_RUNTIME but referenced in ${EBUILD_PHASE} phase" \
				"for ${CATEGORY}/${PF}"
		fi
	fi

	contains_word "${u}" "${USE}"
	(( $? == invert ? 1 : 0 ))
}

use_with() {
	__use_configure_option with without "$@"
}

use_enable() {
	__use_configure_option enable disable "$@"
}

# Prints a configure option on behalf of use_with() and use_enable(). The first
# and second parameters shall be taken as the words that precede the option name
# if the USE flag is enabled or disabled, respectively. The remaining parameters
# shall be taken as those of the calling function. If no USE flag is specified,
# the return value shall be non-zero.
__use_configure_option() {
	local enabled=$1 disabled=$2
	local suffix
	shift 2

	if [[ ! $1 ]]; then
		printf >&2 '!!! %s\n' \
			"${FUNCNAME[1]}() called without a parameter." \
			"${FUNCNAME[1]} <USEFLAG> [<flagname> [value]]"
		return 1
	fi

	# PMS forbids the one-argument form for negated flags. Were it
	# permitted, the option name would default to that of the flag,
	# <exclamation-mark> included.
	if [[ $1 == !* && ! $2 ]]; then
		die "${FUNCNAME[1]}: ${1@Q} requires an option name"
	fi

	if ___eapi_use_enable_empty_third_arg; then
		suffix=${3+=$3}
	else
		suffix=${3:+=$3}
	fi

	if use "$1"; then
		printf '%s\n' "--${enabled}-${2:-$1}${suffix}"
	else
		printf '%s\n' "--${disabled}-${2:-$1}"
	fi
}

unpack() {
	local created_symlink bzip2_cmd basename output srcdir suffix name f
	local -A suffix_by
	local -a suffixes
	local -x XZ_OPT

	if (( $# == 0 )); then
		die "unpack: too few arguments (got 0; expected at least 1)"
	fi

	# Define an array of supported suffixes, case-sensitively.
	# https://projects.gentoo.org/pms/8/pms.html#x1-13500012.3.15
	suffixes=(
		a
		bz
		bz2
		deb
		gz
		jar
		lzma
		tar
		tar.bz
		tar.bz2
		tar.gz
		tar.lzma
		tar.Z
		tbz
		tbz2
		tgz
		Z
		zip
		ZIP
	)
	___eapi_unpack_supports_7z  && suffixes+=( 7z 7Z )
	___eapi_unpack_supports_lha && suffixes+=( lha LHa LHA lzh )
	___eapi_unpack_supports_rar && suffixes+=( rar RAR )
	___eapi_unpack_supports_txz && suffixes+=( tar.xz txz )
	___eapi_unpack_supports_xz  && suffixes+=( xz )

	# Compose a finalised dictionary of supported suffixes.
	if ! ___eapi_unpack_matches_case; then
		# Induce lowercase conversion upon all subsequent assignments.
		typeset -l suffix
	fi
	for suffix in "${suffixes[@]}"; do
		suffix_by[$suffix]=
	done

	# Honour the user's choice of bzip2 decompressor, if specified.
	for name in PORTAGE_BUNZIP2_CMD PORTAGE_BZIP2_CMD; do
		if [[ ${!name} == +([![:blank:]\"\']) ]]; then
			bzip2_cmd=${!name}
			break
		fi
	done

	# Ensure that xz(1) operates in its multi-threaded mode.
	XZ_OPT="-T${| ___makeopts_jobs; }"

	for f; do
		# wrt PMS 12.3.15 Misc Commands
		if [[ ${f} != */* ]]; then
			# filename without path of any kind
			srcdir=${DISTDIR}/
		elif [[ ${f} == ./* ]]; then
			# relative path starting with './'
			srcdir=
		elif ___eapi_unpack_allows_abs_paths; then
			# EAPI 6 allows absolute and deep relative paths
			srcdir=
			if [[ ${f} == "${DISTDIR%/}"/* ]]; then
				eqawarn "QA Notice: unpack called with redundant \${DISTDIR} in path"
			fi
		elif [[ ${f} == "${DISTDIR%/}"/* ]]; then
			die "Arguments to unpack() cannot begin with \${DISTDIR} in EAPI ${EAPI}"
		elif [[ ${f} == /* ]]; then
			die "Arguments to unpack() cannot be absolute in EAPI ${EAPI}"
		else
			die "Relative paths to unpack() must be prefixed with './' in EAPI ${EAPI}"
		fi

		# Tolerate only regular files that are non-empty.
		if [[ ! -f ${srcdir}${f} ]]; then
			die "unpack: ${f@Q} either does not exist or is not a regular file"
		elif [[ ! -s ${srcdir}${f} ]]; then
			die "unpack: ${f@Q} cannot be unpacked because it is an empty file"
		fi


		# Extract the suffix of the filename.
		basename=${f##*/}
		suffix=
		if [[ ${basename} =~ \.([Tt][Aa][Rr]\.)?[^.]+$ ]]; then
			suffix=${BASH_REMATCH[0]#.}
		fi

		# Skip any files bearing unsupported suffixes.
		if [[ ${suffix} && -v 'suffix_by[$suffix]' ]]; then
			__vecho ">>> Unpacking ${f@Q} to ${PWD}"
		else
			__vecho "=== Skipping unpack of ${f@Q}"
			continue
		fi

		case ${suffix,,} in
			7z)
				if ! output=$(7z x -y "${srcdir}${f}"); then
					printf '%s\n' "${output}" >&2
					false
				fi
				;;
			a)
				ar x "${srcdir}${f}"
				;;
			bz|bz2)
				"${bzip2_cmd-bzip2}" -dc -- "${srcdir}${f}" > "${basename%.*}"
				;;
			deb)
				# Unpacking .deb archives can not always be done with
				# `ar`.  For instance on AIX this doesn't work out.
				# If `ar` is not the GNU binutils version and we have
				# `deb2targz` installed, prefer it over `ar` for that
				# reason.  We just make sure on AIX `deb2targz` is
				# installed.
				if { hash deb2targz && ! ar --version | grep -q '^GNU ar'; } 2>/dev/null; then
					# deb2targz always extracts into the same directory as
					# the source file, so create a symlink in the current
					# working directory if necessary.
					if [[ ! "${srcdir}${f}" -ef "${basename}" ]]; then
						created_symlink=1
						ln -sf "${srcdir}${f}" "${basename}"
					fi \
					&& deb2targz "${basename}" \
					&& { (( ! created_symlink )) || rm -f "${basename}"; } \
					&& set -- "${basename%.deb}".tar.* \
					&& mv -f "$1" "data.tar.${1##*.}"
				else
					ar x "${srcdir}${f}"
				fi
				;;
			gz|z)
				gzip -dc -- "${srcdir}${f}" > "${basename%.*}"
				;;
			jar|zip)
				# unzip will interactively prompt under some error conditions,
				# as reported in bug #336285. Inducing EOF on STDIN makes for
				# an adequate countermeasure.
				unzip -qo "${srcdir}${f}" </dev/null
				;;
			lha|lzh)
				lha xfq "${srcdir}${f}"
				;;
			lzma)
				xz -F lzma -dc -- "${srcdir}${f}" > "${basename%.*}"
				;;
			rar)
				unrar x -idq -o+ "${srcdir}${f}"
				;;
			tar.bz|tar.bz2|tbz|tbz2)
				gtar --use-compress-program="${bzip2_cmd-bzip2} -c" -xof "${srcdir}${f}"
				;;
			tar|tar.*|tgz)
				# GNU tar recognises various file suffixes, for
				# which it is able to execute the appropriate
				# decompressor. They are documented by the
				# (info) manual for the -a option.
				gtar --warning=decompress-program -xof "${srcdir}${f}"
				;;
			txz)
				gtar -xJof "${srcdir}${f}"
				;;
			xz)
				xz -dc -- "${srcdir}${f}" > "${basename%.*}"
				;;
		esac || die "unpack: failure unpacking ${f@Q}"
	done

	# Do not chmod '.' since it's probably ${WORKDIR} and PORTAGE_WORKDIR_MODE
	# should be preserved.
	find . -mindepth 1 -maxdepth 1 ! -type l -exec "${PORTAGE_BIN_PATH}/chmod-lite" {} +
}

econf() {
	local x
	local pid=${BASHPID}

	if ! ___eapi_has_prefix_vars; then
		local EPREFIX=
	fi

	local ___phase_func
	__ebuild_arg_to_phase "${EBUILD_PHASE}" ___phase_func
	if [[ -n ${___phase_func} ]] ; then
		if ! ___eapi_has_src_configure; then
			[[ ${___phase_func} != src_compile ]] && \
				eqawarn "QA Notice: econf called in" \
					"${___phase_func} instead of src_compile"
		else
			[[ ${___phase_func} != src_configure ]] && \
				eqawarn "QA Notice: econf called in" \
					"${___phase_func} instead of src_configure"
		fi
	fi

	: ${ECONF_SOURCE:=.}
	if [[ -x "${ECONF_SOURCE}/configure" ]]; then
		if [[ -n ${CONFIG_SHELL} && \
			"$(head -n1 "${ECONF_SOURCE}/configure")" =~ ^'#!'[[:space:]]*/bin/sh([[:space:]]|$) ]] ; then

			cp -p "${ECONF_SOURCE}/configure" "${ECONF_SOURCE}/configure._portage_tmp_.${pid}" || die
			sed -i \
				-e "1s:^#![[:space:]]*/bin/sh:#!${CONFIG_SHELL}:" \
				"${ECONF_SOURCE}/configure._portage_tmp_.${pid}" \
				|| die "Substition of shebang in '${ECONF_SOURCE}/configure' failed"

			# Preserve timestamp, see bug #440304
			touch -r "${ECONF_SOURCE}/configure" "${ECONF_SOURCE}/configure._portage_tmp_.${pid}" || die
			mv -f "${ECONF_SOURCE}/configure._portage_tmp_.${pid}" "${ECONF_SOURCE}/configure" || die
		fi

		if [[ -e "${EPREFIX}"/usr/share/gnuconfig/ ]]; then
			find "${WORKDIR}" -type f '(' \
			-name config.guess -o -name config.sub ')' -print0 | \
			while read -r -d $'\0' x ; do
				__vecho " * econf: updating ${x/${WORKDIR}\/} with ${EPREFIX}/usr/share/gnuconfig/${x##*/}"

				# Make sure we do this atomically incase we're run in parallel, bug #487478
				cp -f "${EPREFIX}"/usr/share/gnuconfig/"${x##*/}" "${x}.${pid}"
				mv -f "${x}.${pid}" "${x}"
			done
		fi

		local conf_args=()
		if ___eapi_econf_disables_dep_tracking || ___eapi_econf_disables_silent_rules || ___eapi_econf_sets_docdirs || ___eapi_econf_sets_sysroot; then
			local conf_help=${ "${ECONF_SOURCE}/configure" --help 2>/dev/null; }

			if ___eapi_econf_sets_datarootdir; then
				if [[ ${conf_help} == *--datarootdir* ]]; then
					conf_args+=( --datarootdir="${EPREFIX}"/usr/share )
				fi
			fi

			if ___eapi_econf_disables_dep_tracking; then
				if [[ ${conf_help} == \
						*--disable-dependency-tracking[^A-Za-z0-9+_.-]* ]]; then
					conf_args+=( --disable-dependency-tracking )
				fi
			fi

			if ___eapi_econf_disables_silent_rules; then
				if [[ ${conf_help} == \
						*--disable-silent-rules[^A-Za-z0-9+_.-]* ]]; then
					conf_args+=( --disable-silent-rules )
				fi
			fi

			if ___eapi_econf_disables_static; then
				if [[ ${conf_help} == *--enable-shared[^A-Za-z0-9+_.-]* &&
						${conf_help} == *--enable-static[^A-Za-z0-9+_.-]* ]]; then
					conf_args+=( --disable-static )
				fi
			fi

			if ___eapi_econf_sets_docdirs; then
				if [[ ${conf_help} == *--docdir* ]]; then
					conf_args+=( --docdir="${EPREFIX}/usr/share/doc/${PF}" )
				fi

				if [[ ${conf_help} == *--htmldir* ]]; then
					conf_args+=( --htmldir="${EPREFIX}/usr/share/doc/${PF}/html" )
				fi
			fi

			if ___eapi_econf_sets_sysroot; then
				if [[ ${conf_help} == *--with-sysroot[^A-Za-z0-9+_.-]* ]]; then
					conf_args+=( --with-sysroot="${ESYSROOT:-/}" )
				fi
			fi
		fi

		# If the profile defines a location to install libs to aside from default, pass it on.
		# If the ebuild passes in --libdir, they're responsible for the libdir fun.
		local libdir libdir_var="LIBDIR_${ABI}"
		if [[ -n ${ABI} && -n ${!libdir_var} ]] ; then
			libdir=${!libdir_var}
		fi

		# Record the first occurrence of each option affecting libdir.
		local libdir_opt exec_prefix_opt prefix_opt
		for x; do
			case ${x} in
				--libdir=*)
					: "${libdir_opt:=${x}}"
					;;
				--exec-prefix=*)
					: "${exec_prefix_opt:=${x}}"
					;;
				--prefix=*)
					: "${prefix_opt:=${x}}"
			esac
		done

		if [[ -n ${libdir} && ! ${libdir_opt} ]] ; then
			export CONF_PREFIX=${exec_prefix_opt:-${prefix_opt}}

			: ${CONF_PREFIX:=${EPREFIX}/usr}
			CONF_PREFIX=${CONF_PREFIX#*=}

			[[ ${CONF_PREFIX} != /* ]] && CONF_PREFIX="/${CONF_PREFIX}"
			[[ ${libdir} != /* ]] && libdir="/${libdir}"

			conf_args+=(
				--libdir="${| __strip_duplicate_slashes "${CONF_PREFIX}${libdir}"; }"
			)
		fi

		# Handle arguments containing quoted whitespace (see bug #457136).
		eval "local -a EXTRA_ECONF=(${EXTRA_ECONF})"

		set -- \
			--prefix="${EPREFIX}"/usr \
			${CBUILD:+--build=${CBUILD}} \
			--host=${CHOST} \
			${CTARGET:+--target=${CTARGET}} \
			--mandir="${EPREFIX}"/usr/share/man \
			--infodir="${EPREFIX}"/usr/share/info \
			--datadir="${EPREFIX}"/usr/share \
			--sysconfdir="${EPREFIX}"/etc \
			--localstatedir="${EPREFIX}"/var/lib \
			"${conf_args[@]}" \
			"$@" \
			"${EXTRA_ECONF[@]}"
		__vecho "${ECONF_SOURCE}/configure" "$@"

		if ! "${ECONF_SOURCE}/configure" "$@" ; then
			if [[ -s config.log ]]; then
				printf '%s\n' \
					"" \
					"!!! Please attach the following file when seeking support:" \
					"!!! ${PWD}/config.log"
			fi

			# econf dies unconditionally in EAPIs 0 to 3
			___eapi_helpers_die_on_failure || die "econf failed"
			__helpers_die "econf failed"
			return 1
		fi
	elif [[ -f "${ECONF_SOURCE}/configure" ]]; then
		die "configure is not executable"
	else
		die "no configure script found"
	fi
}

einstall() {
	if ! ___eapi_has_einstall; then
		die "'${FUNCNAME}' has been banned for EAPI '${EAPI}'"
		exit 1
	fi

	# CONF_PREFIX is only set if they didn't pass in libdir above.
	local LOCAL_EXTRA_EINSTALL="${EXTRA_EINSTALL}"
	if ! ___eapi_has_prefix_vars; then
		local ED=${D}
	fi

	local libdir libdir_var="LIBDIR_${ABI}"
	if [[ -n "${ABI}" && -n "${!libdir_var}" ]]; then
		libdir="${!libdir_var}"
	fi

	if [[ "${libdir}" && -v CONF_PREFIX ]]; then
		local destlibdir="${D%/}/${CONF_PREFIX}/${libdir}"
		destlibdir=${| __strip_duplicate_slashes "${destlibdir}"; }
		LOCAL_EXTRA_EINSTALL="libdir=${destlibdir} ${LOCAL_EXTRA_EINSTALL}"
	fi

	if [[ -f Makefile || -f GNUmakefile || -f makefile ]] ; then
		if [[ "${PORTAGE_DEBUG}" == "1" ]]; then
			${MAKE:-make} -n prefix="${ED%/}/usr" \
				datadir="${ED%/}/usr/share" \
				infodir="${ED%/}/usr/share/info" \
				localstatedir="${ED%/}/var/lib" \
				mandir="${ED%/}/usr/share/man" \
				sysconfdir="${ED%/}/etc" \
				${LOCAL_EXTRA_EINSTALL} \
				${MAKEOPTS} -j1 \
				"$@" ${EXTRA_EMAKE} install
		fi

		if ! ${MAKE:-make} prefix="${ED%/}/usr" \
			datadir="${ED%/}/usr/share" \
			infodir="${ED%/}/usr/share/info" \
			localstatedir="${ED%/}/var/lib" \
			mandir="${ED%/}/usr/share/man" \
			sysconfdir="${ED%/}/etc" \
			${LOCAL_EXTRA_EINSTALL} \
			${MAKEOPTS} -j1 \
			"$@" ${EXTRA_EMAKE} install
		then
			__helpers_die "einstall failed"
			return 1
		fi
	else
		die "no Makefile found"
	fi
}

__eapi0_pkg_nofetch() {
	[[ -z ${A} ]] && return

	elog "The following files cannot be fetched for ${PN}:"
	local x
	for x in ${A}; do
		elog "   ${x}"
	done
}

__eapi0_src_unpack() {
	[[ -n ${A} ]] && unpack ${A}
}

__eapi0_src_compile() {
	if [[ -x ./configure ]]; then
		econf
	fi
	__eapi2_src_compile
}

__eapi0_src_test() {
	# Prevent MAKEOPTS from resetting MAKEFLAGS jobserver mode for bug 692576.
	[[ -n ${MAKEFLAGS} ]] && local MAKEOPTS=""

	# Since we don't want emake's automatic die
	# support (EAPI 4 and later), and we also don't
	# want the warning messages that it produces if
	# we call it in 'nonfatal' mode, we use emake_cmd
	# to emulate the desired parts of emake behavior.
	local emake_cmd="${MAKE:-make} ${MAKEOPTS} ${EXTRA_EMAKE}"
	local internal_opts=
	if ___eapi_default_src_test_runs_serial; then
		internal_opts+=" -j1"
	fi

	if ${emake_cmd} ${internal_opts} check -n &> /dev/null; then
		__vecho "${emake_cmd} ${internal_opts} check" >&2
		${emake_cmd} ${internal_opts} check || \
			die "Make check failed. See above for details."
	elif ${emake_cmd} ${internal_opts} test -n &> /dev/null; then
		__vecho "${emake_cmd} ${internal_opts} test" >&2
		${emake_cmd} ${internal_opts} test || \
			die "Make test failed. See above for details."
	fi
}

__eapi1_src_compile() {
	__eapi2_src_configure
	__eapi2_src_compile
}

__eapi2_src_prepare() {
	:
}

__eapi2_src_configure() {
	if [[ -x ${ECONF_SOURCE:-.}/configure ]] ; then
		econf
	fi
}

__eapi2_src_compile() {
	if [[ -f Makefile || -f GNUmakefile || -f makefile ]]; then
		emake || die "emake failed"
	fi
}

__eapi4_src_install() {
	local -a REPLY
	local path

	if [[ -f Makefile || -f GNUmakefile || -f makefile ]] ; then
		emake DESTDIR="${D}" install
	fi

	# For EAPIs 4 and 5, PMS requires that the default documentation be
	# installed if DOCS is undeclared, rather than unassigned.
	# https://projects.gentoo.org/pms/4/pms.html#x1-10400010.1.9
	if ! declare -p DOCS &>/dev/null; then
		for path in \
			README* ChangeLog AUTHORS NEWS TODO CHANGES THANKS \
			BUGS FAQ CREDITS CHANGELOG
		do
			[[ -s ${path} ]] && dodoc "${path}"
		done
	else
		__expand_words "${DOCS@a}" "${DOCS[@]}"
		dodoc "${REPLY[@]}"
	fi
}

__eapi6_src_prepare() {
	local -a REPLY

	if __expand_words "${PATCHES@a}" "${PATCHES[@]}"; then
		eapply "$@" "${REPLY[@]}"
	fi
	eapply_user
}

__expand_words() {
	local attr=$1
	local IFS
	shift

	case ${attr} in
		*a*)
			REPLY=( "$@" )
			;;
		*A*)
			# PMS makes no provision for associative arrays, and
			# there is no telling whether the keys or the values
			# ought to be the words. Yield none.
			REPLY=()
			;;
		*)
			# shellcheck disable=2206
			REPLY=( $* )
	esac
	(( ${#REPLY[@]} ))
}

__eapi6_src_install() {
	if [[ -f Makefile || -f GNUmakefile || -f makefile ]] ; then
		emake DESTDIR="${D}" install
	fi

	einstalldocs
}

__eapi8_src_prepare() {
	__eapi6_src_prepare --
}

___best_version_and_has_version_common() {
	local atom root root_arg
	local -a eprefix_arg=()

	case $1 in
		--host-root|-r|-d|-b)
			root_arg=$1
			shift ;;
	esac
	atom=$1
	shift
	[[ $# -gt 0 ]] && die "${FUNCNAME[1]}: unused argument(s): $*"

	case ${root_arg} in
		"") if ___eapi_has_prefix_vars; then
				root=${ROOT%/}/${EPREFIX#/}
			else
				root=${ROOT}
			fi ;;
		--host-root)
			if ! ___eapi_version_query_has_host_root; then
				die "${FUNCNAME[1]}: option ${root_arg} is not supported with EAPI ${EAPI}"
			fi

			if ___eapi_has_prefix_vars; then
				# Since portageq requires the root argument be consistent
				# with EPREFIX, ensure consistency here (bug #655414).
				root=/${PORTAGE_OVERRIDE_EPREFIX#/}
				eprefix_arg=(EPREFIX="${PORTAGE_OVERRIDE_EPREFIX}")
			else
				root=/
			fi ;;
		-r|-d|-b)
			if ! ___eapi_version_query_has_root_opts; then
				die "${FUNCNAME[1]}: option ${root_arg} is not supported with EAPI ${EAPI}"
			fi
			if ___eapi_has_prefix_vars; then
				case ${root_arg} in
					-r) root=${ROOT%/}/${EPREFIX#/} ;;
					-d) root=${ESYSROOT:-/} ;;
					-b)
						# Use /${PORTAGE_OVERRIDE_EPREFIX#/} to support older
						# EAPIs, as it is equivalent to BROOT.
						root=/${PORTAGE_OVERRIDE_EPREFIX#/}
						eprefix_arg=(EPREFIX="${PORTAGE_OVERRIDE_EPREFIX}")
						;;
				esac
			else
				case ${root_arg} in
					-r) root=${ROOT:-/} ;;
					-d) root=${SYSROOT:-/} ;;
					-b) root=/ ;;
				esac
			fi ;;
	esac

	local retval
	if [[ -n ${PORTAGE_IPC_DAEMON} ]] ; then
		# The daemon answers with the settings of the main portage
		# process, so ebuild-ipc needs neither SYSROOT nor EPREFIX.
		__ebuild_ipc "${FUNCNAME[1]}" "${root}" "${atom}"
		retval=$?
	else
		# If ROOT is set to / above then SYSROOT cannot point elsewhere.
		# Even if ROOT is untouched, setting SYSROOT=/ for this command
		# will always work.
		env SYSROOT=/ "${eprefix_arg[@]}" \
			"${PORTAGE_BIN_PATH}"/portageq-wrapper "${FUNCNAME[1]}" "${root}" "${atom}"
		retval=$?
	fi

	case "${retval}" in
		0|1)
			return ${retval}
			;;
		2)
			die "${FUNCNAME[1]}: invalid atom: ${atom}"
			;;
		*)
			if [[ -n ${PORTAGE_IPC_DAEMON} ]]; then
				die "${FUNCNAME[1]}: unexpected ebuild-ipc exit code: ${retval}"
			else
				die "${FUNCNAME[1]}: unexpected portageq exit code: ${retval}"
			fi
			;;
	esac
}

# @FUNCTION: has_version
# @USAGE: [--host-root|-r|-d|-b] <DEPEND ATOM>
# @DESCRIPTION:
# Return true if given package is installed. Otherwise return false.
# Callers may override the ROOT variable in order to match packages from an
# alternative ROOT.
has_version() {
	___best_version_and_has_version_common "$@"
}

# @FUNCTION: best_version
# @USAGE: [--host-root|-r|-d|-b] <DEPEND ATOM>
# @DESCRIPTION:
# Returns highest installed matching category/package-version (without .ebuild).
# Callers may override the ROOT variable in order to match packages from an
# alternative ROOT.
best_version() {
	___best_version_and_has_version_common "$@"
}

portageq() {
	die "portageq is not allowed in ebuild scope"
}

if ___eapi_has_get_libdir; then
	get_libdir() {
		local libdir_var="LIBDIR_${ABI}"
		local libdir="lib"

		[[ -n ${ABI} && -n ${!libdir_var} ]] && libdir=${!libdir_var}

		printf '%s\n' "${libdir}"
	}
fi

if ___eapi_has_einstalldocs; then
	einstalldocs() (
		local -a REPLY
		local file

		# PMS requires that the default documentation be installed if
		# DOCS is unassigned. An empty array counts as assigned, but an
		# array declared without a value does not. These two cases are
		# distinguished by checking the output of the declare builtin
		# for an <equals-sign>.
		if [[ ${ declare -p DOCS 2>/dev/null; } != *=* ]]; then
			for file in \
				README* ChangeLog AUTHORS NEWS TODO CHANGES \
				THANKS BUGS FAQ CREDITS CHANGELOG
			do
				if [[ -f ${file} && -s ${file} ]]; then
					docinto / && dodoc "${file}"
				fi
			done
		elif __expand_words "${DOCS@a}" "${DOCS[@]}"; then
			docinto / && dodoc -r "${REPLY[@]}"
		fi

		if __expand_words "${HTML_DOCS@a}" "${HTML_DOCS[@]}"; then
			docinto html && dodoc -r "${REPLY[@]}"
		fi
	)
fi

if ___eapi_has_eapply; then
	# For BSD userland support, use gpatch if available.
	if hash gpatch 2>/dev/null; then
		patch() { gpatch "$@"; }
	fi

	__eapply_patch() {
		local prefix=$1 patch=$2 output IFS
		shift 2

		ebegin "${prefix:-Applying }${patch##*/}"
		# -p1 as a sane default
		# -f to avoid interactivity
		# -g0 to guarantee no VCS interaction
		# --no-backup-if-mismatch not to pollute the sources
		set -- -p1 -f -g0 --no-backup-if-mismatch "$@"
		if output=${ LC_ALL= LC_MESSAGES=C patch "$@" < "${patch}" 2>&1; }; then
			# The patch was successfully applied. Maintain silence
			# unless applied with fuzz.
			if [[ ${output} == *[0-9]' with fuzz '[0-9]* ]]; then
				printf '%s\n' "${output}"
			fi
			eend 0
		else
			printf '%s\n' "${output}" >&2
			eend 1
			__helpers_die "patch ${*@Q} failed with ${patch@Q}"
		fi
	}

	eapply() {
		local LC_ALL LC_COLLATE=C f i path
		local -a operands options

		# PMS mandates an unconventional option parsing scheme whereby
		# the rule that options must precede non-option arguments is
		# only enforced in the case that no "--" argument is found.
		# https://projects.gentoo.org/pms/8/pms.html#x1-127001r1
		while (( $# )); do
			case $1 in
				--)
					break
					;;
				*)
					options+=("$1")
			esac
			shift
		done

		if (( $# )); then
			# The "--" argument was encountered. Forward those to
			# its left to the patch(1) utility, while considering
			# those to its right as eapply operands.
			shift
			operands=("$@")
		else
			# Restore the positional parameters and parse normally.
			set -- "${options[@]}"
			options=()

			while (( $# )); do
				case $1 in
					-*)
						if (( ! ${#operands[@]} )); then
							options+=("$1")
						else
							die "eapply: options must precede non-option arguments"
						fi
						;;
					*)
						operands+=("$1")
				esac
				shift
			done
		fi

		if (( ! ${#operands[@]} )); then
			die "eapply: no operands were specified"
		fi

		for path in "${operands[@]}"; do
			if [[ -d ${path} ]]; then
				i=0
				for f in "${path}"/*; do
					if [[ ${f} == *.@(diff|patch) ]]; then
						if (( i++ == 0 )); then
							einfo "Applying patches from ${path} ..."
						fi
						__eapply_patch '  ' "${f}" "${options[@]}" || return
					fi
				done
				if (( i == 0 )); then
					die "No *.{patch,diff} files in directory ${path}"
				fi
			else
				__eapply_patch '' "${path}" "${options[@]}" || return
			fi
		done
	}
fi

if ___eapi_has_eapply_user; then
	# Considers the first operand as a directory pathname and attempts to
	# read its immediate entries into an array variable named 'dirents'. If
	# the operand is unspecified or empty, the current working directory
	# shall be read. The array indices might not begin from 0, and might
	# not be contiguous. If both the . and .. entries are seen, the return
	# value shall be 0. Otherwise, it shall be greater than 0.
	__readdir() {
		local path=$1
		local reset_shopts count i

		# Unless disabled, the globskipdots option prevents the matching
		# of the . and .. entries.
		reset_shopts=${ shopt -p globskipdots nullglob extglob; }
		shopt -u globskipdots
		shopt -s nullglob extglob
		[[ ${path} && ${path} != */ ]] && path+=/
		eval 'dirents=( "${path}"@(.?(.)|*) );' "${reset_shopts}"

		# For the . and .. entries to exist implies beyond a reasonable
		# doubt that the path is a directory and was successfully read.
		for i in "${!dirents[@]}"; do
			if [[ ${dirents[i]##*/} == .?(.) ]]; then
				unset -v 'dirents[i]'
				(( ++count == 2 )) && return
			fi
		done
		return 1
	}

	eapply_user() {
		local basename basedir columns tagfile hr d f
		local -A patch_by
		local -a dirents

		[[ ${EBUILD_PHASE} == prepare ]] || \
			die "eapply_user() called during invalid phase: ${EBUILD_PHASE}"

		# Keep path in __dyn_prepare in sync!
		tagfile=${T}/.portage_user_patches_applied
		[[ -f ${tagfile} ]] && return
		>> "${tagfile}"

		basedir=${PORTAGE_CONFIGROOT%/}/etc/portage/patches

		# Patches from all matched directories are combined into a
		# sorted (POSIX order) list of the patch basenames. Patches
		# in more-specific directories override patches of the same
		# basename found in less-specific directories. An empty patch
		# (or /dev/null symlink) negates a patch with the same
		# basename found in a less-specific directory.
		#
		# order of specificity:
		# 1. ${CATEGORY}/${P}-${PR} (note: -r0 desired to avoid applying
		#    ${P} twice)
		# 2. ${CATEGORY}/${P}
		# 3. ${CATEGORY}/${PN}
		# all of the above may be optionally followed by a slot
		for d in "${basedir}"/"${CATEGORY}"/{"${PN}","${P}","${P}-${PR}"}{,":${SLOT%/*}"}; do
			if ! __readdir "${d}" && [[ -e ${d} || -L ${d} ]]; then
				__helpers_die "eapply_user: ${d@Q} exists but can't be opened as a directory by ${PORTAGE_BUILD_USER@Q}"
				return
			fi
			for f in "${dirents[@]}"; do
				if [[ ${f} == *.@(diff|patch) ]]; then
					basename=${f##*/}
					if [[ -s ${f} ]]; then
						patch_by[$basename]=${f}
					else
						unset -v 'patch_by[$basename]'
					fi
				fi
			done
		done

		if (( ${#patch_by[@]} > 0 )); then
			mkdir -p -- "${PORTAGE_BUILDDIR}"/build-info || die "eapply_user: could not create build-info directory"
			local userpatch_digests="${PORTAGE_BUILDDIR}"/build-info/user_patch.digests
			local userpatches_hash="${PORTAGE_BUILDDIR}"/build-info/USER_PATCHES

			columns=${| __get_columns; }
			printf -v hr "%$(( columns > 3 ? columns - 3 : 0 ))s"
			hr=${hr//?/=}

			einfo "${PORTAGE_COLOR_INFO}${hr}${PORTAGE_COLOR_NORMAL}"
			einfo "Applying user patches from ${basedir} ..."

			local hash
			local total=""
			while IFS= read -rd '' basename; do
				eapply -- "${patch_by[$basename]}"

				hash=${ sha256sum < "${patch_by[$basename]}"; } \
				&& hash=${hash%% *} \
				&& total+="${hash}" \
				&& printf '%s\0' "${hash}" "${basename}" >> "${userpatch_digests}" \
				|| die "eapply_user: could not generate individual user patch digests"
			done < <(printf '%s\0' "${!patch_by[@]}" | LC_ALL=C sort -z)

			hash=${ printf '%s' "${total}" | sha256sum; } \
			&& printf '%s\n' "${hash%% *}" > "${userpatches_hash}" \
			|| die "eapply_user: could not generate hash over all user patches"

			einfo "User patches applied."
			einfo "${PORTAGE_COLOR_INFO}${hr}${PORTAGE_COLOR_NORMAL}"
		fi
	}
fi

if ___eapi_has_in_iuse; then
	in_iuse() {
		if [[ ! $1 ]]; then
			printf >&2 '!!! %s\n' \
				"in_iuse() called without a parameter." \
				"in_iuse <USEFLAG>"
			die "in_iuse() called without a parameter"
		fi

		contains_word "$1" "${IUSE_EFFECTIVE}"
	}
fi

if ___eapi_has_pipestatus; then
	pipestatus() {
		local status=( "${PIPESTATUS[@]}" )
		local verbose ret=0 IFS s

		[[ ${1} == -v ]] && { verbose=1; shift; }
		[[ $# -ne 0 ]] && die "usage: pipestatus [-v]"

		for s in "${status[@]}"; do
			[[ ${s} -ne 0 ]] && ret=${s}
		done

		[[ ${verbose} ]] && printf '%s\n' "${status[*]}"
		return "${ret}"
	}
fi

if ___eapi_has_edo; then
	edo() {
		local out qa a

		[[ $# -ge 1 ]] || die "edo: at least one argument needed"

		for a; do
			# quote if (and only if) necessary
			if printf -v qa %q "${a}"; [[ ${qa} == "${a}" ]]; then
				out+=" ${a}"
			else
				out+=" ${a@Q}"
			fi
		done

		einfon
		printf '%s\n' "${out:1}" >&2
		"$@" || __helpers_die "edo: failed to run command: ${1}"
	}
fi
