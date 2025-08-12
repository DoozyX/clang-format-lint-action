#!/usr/bin/env python
"""A wrapper script around clang-format, suitable for linting multiple files
and to use for continuous integration.

This is an alternative API for the clang-format command line.
It runs over multiple files and directories in parallel.
A diff output is produced and a sensible exit code is returned.

"""

from __future__ import print_function, unicode_literals

import argparse
import codecs
import difflib
import errno
import fnmatch
import io
import multiprocessing
import os
import signal
import subprocess
import sys
import traceback
import re
from distutils.util import strtobool

from functools import partial

try:
    from subprocess import DEVNULL  # py3k
except ImportError:
    DEVNULL = open(os.devnull, "wb")


DEFAULT_EXTENSIONS = "c,h,C,H,cpp,hpp,cc,hh,c++,h++,cxx,hxx"
DEFAULT_CLANG_FORMAT_IGNORE = ".clang-format-ignore"


class ExitStatus:
    SUCCESS = 0
    DIFF = 1
    TROUBLE = 2


def excludes_from_file(ignore_file):
    excludes = []
    try:
        with io.open(ignore_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    # ignore comments
                    continue
                pattern = line.rstrip()
                if not pattern:
                    # allow empty lines
                    continue
                excludes.append(pattern)
    except EnvironmentError as e:
        if e.errno != errno.ENOENT:
            raise
    return excludes


def list_files(files, recursive=False, extensions=None, exclude=None):
    if extensions is None:
        extensions = []
    if exclude is None:
        exclude = []

    out = []
    for file in files:
        if recursive and os.path.isdir(file):
            for dirpath, dnames, fnames in os.walk(file):
                fpaths = [os.path.join(dirpath, fname) for fname in fnames]
                for pattern in exclude:
                    # os.walk() supports trimming down the dnames list
                    # by modifying it in-place,
                    # to avoid unnecessary directory listings.
                    dnames[:] = [
                        x
                        for x in dnames
                        if not fnmatch.fnmatch(os.path.join(dirpath, x), pattern)
                    ]
                    fpaths = [x for x in fpaths if not fnmatch.fnmatch(x, pattern)]
                for f in fpaths:
                    ext = os.path.splitext(f)[1][1:]
                    if ext in extensions:
                        out.append(f)
        else:
            out.append(file)
    return out


def make_diff(file, original, reformatted):
    return list(
        difflib.unified_diff(
            original,
            reformatted,
            fromfile="{}\t(original)".format(file),
            tofile="{}\t(reformatted)".format(file),
            n=3,
        )
    )


class DiffError(Exception):
    def __init__(self, message, errs=None):
        super(DiffError, self).__init__(message)
        self.errs = errs or []


class UnexpectedError(Exception):
    def __init__(self, message, exc=None):
        super(UnexpectedError, self).__init__(message)
        self.formatted_traceback = traceback.format_exc()
        self.exc = exc


def run_clang_format_diff_wrapper(args, file):
    try:
        ret = run_clang_format_diff_multiple_versions(args, file)
        return ret
    except DiffError:
        raise
    except Exception as e:
        raise UnexpectedError("{}: {}: {}".format(file, e.__class__.__name__, e), e)


def run_clang_format_diff(args, file):
    try:
        with io.open(file, "r", encoding="utf-8") as f:
            original = f.readlines()
    except IOError as exc:
        raise DiffError(str(exc))
    invocation = [args.clang_format_executable, file]
    if args.style:
        invocation.append("-style=" + args.style)
    if args.inplace:
        invocation.append("-i")

    # Use of utf-8 to decode the process output.
    #
    # Hopefully, this is the correct thing to do.
    #
    # It's done due to the following assumptions (which may be incorrect):
    # - clang-format will returns the bytes read from the files as-is,
    #   without conversion, and it is already assumed that the files use utf-8.
    # - if the diagnostics were internationalized, they would use utf-8:
    #   > Adding Translations to Clang
    #   >
    #   > Not possible yet!
    #   > Diagnostic strings should be written in UTF-8,
    #   > the client can translate to the relevant code page if needed.
    #   > Each translation completely replaces the format string
    #   > for the diagnostic.
    #   > -- http://clang.llvm.org/docs/InternalsManual.html#internals-diag-translation
    #
    # It's not pretty, due to Python 2 & 3 compatibility.
    encoding_py3 = {}
    if sys.version_info[0] >= 3:
        encoding_py3["encoding"] = "utf-8"

    try:
        proc = subprocess.Popen(
            invocation,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            **encoding_py3,
        )
    except OSError as exc:
        raise DiffError(
            "Command '{}' failed to start: {}".format(
                subprocess.list2cmdline(invocation), exc
            )
        )
    proc_stdout = proc.stdout
    proc_stderr = proc.stderr
    if sys.version_info[0] < 3:
        # make the pipes compatible with Python 3,
        # reading lines should output unicode
        encoding = "utf-8"
        proc_stdout = codecs.getreader(encoding)(proc_stdout)
        proc_stderr = codecs.getreader(encoding)(proc_stderr)
    # hopefully the stderr pipe won't get full and block the process
    outs = list(proc_stdout.readlines())
    errs = list(proc_stderr.readlines())
    proc.wait()
    if proc.returncode:
        raise DiffError(
            "Command '{}' returned non-zero exit status {}".format(
                subprocess.list2cmdline(invocation), proc.returncode
            ),
            errs,
        )
    return make_diff(file, original, outs), errs


def run_clang_format_diff_multiple_versions(args, file):
    """
    Try multiple clang-format versions for a file.
    Returns success (empty diff) if ANY version formats the file correctly.
    """
    versions = [v.strip() for v in args.clang_format_versions.split(",") if v.strip()]

    if not versions:
        raise DiffError("No clang-format versions specified")

    last_error = None
    last_errs = []

    for version in versions:
        # Create a copy of args with the specific version executable
        version_args = argparse.Namespace(**vars(args))

        # Try different executable paths in order of preference:
        # 1. Containerized path (for GitHub Action)
        # 2. System path with version suffix (for local usage)
        # 3. System path without version (fallback for single-version local usage)
        possible_executables = [
            "/clang-format/clang-format" + version,  # Containerized
            "clang-format-" + version,  # Local with version
            "clang-format" + version,  # Local with version (no dash)
        ]

        # For single version that might be just "clang-format", add it as fallback
        if len(versions) == 1:
            possible_executables.append("clang-format")

        executable_found = False
        for executable in possible_executables:
            version_args.clang_format_executable = executable

            # Test if this executable exists and works
            try:
                with open(os.devnull, "w") as devnull:
                    subprocess.check_call(
                        [executable, "--version"], stdout=devnull, stderr=devnull
                    )
                executable_found = True
                break
            except (subprocess.CalledProcessError, OSError):
                continue

        if not executable_found:
            # Store error for the first version we can't find
            if last_error is None:
                last_error = DiffError(
                    f"No working clang-format executable found for version {version}"
                )
            continue

        try:
            diff_lines, errs = run_clang_format_diff(version_args, file)
            # If this version produces no diff, the file is correctly formatted
            if not diff_lines:
                return [], errs
            # Store the first version's diff as the "canonical" one to return if all fail
            if last_error is None:
                last_error = diff_lines
                last_errs = errs
        except DiffError as e:
            # Store the error from the first version to return if all fail
            if last_error is None:
                last_error = e
                last_errs = e.errs
            continue
        except Exception:
            # For other exceptions, continue to next version
            continue

    # If we get here, none of the versions produced a clean format
    if isinstance(last_error, Exception):
        raise last_error
    else:
        return last_error, last_errs


def bold_red(s):
    return "\x1b[1m\x1b[31m" + s + "\x1b[0m"


def colorize(diff_lines):
    def bold(s):
        return "\x1b[1m" + s + "\x1b[0m"

    def cyan(s):
        return "\x1b[36m" + s + "\x1b[0m"

    def green(s):
        return "\x1b[32m" + s + "\x1b[0m"

    def red(s):
        return "\x1b[31m" + s + "\x1b[0m"

    for line in diff_lines:
        if line[:4] in ["--- ", "+++ "]:
            yield bold(line)
        elif line.startswith("@@ "):
            yield cyan(line)
        elif line.startswith("+"):
            yield green(line)
        elif line.startswith("-"):
            yield red(line)
        else:
            yield line


def print_diff(diff_lines, use_color):
    if use_color:
        diff_lines = colorize(diff_lines)
    if sys.version_info[0] < 3:
        sys.stdout.writelines((l.encode("utf-8") for l in diff_lines))
    else:
        sys.stdout.writelines(diff_lines)


def print_trouble(prog, message, use_colors):
    error_text = "error:"
    if use_colors:
        error_text = bold_red(error_text)
    print("{}: {} {}".format(prog, error_text, message), file=sys.stderr)


def normalize_paths(paths):
    """
    Normalizes backward slashes in each path in list of paths
    Ex)
        "features/Test\\ Features/feature.cpp" => "features/Test Features/feature.cpp"
    """
    return [path.replace("\\", "") for path in paths]


def split_list_arg(arg):
    """
    If arg is a list containing a single argument it is split into multiple elements.
    Otherwise it is returned unchanged
    Workaround for GHA not allowing list arguments
    """
    # pattern matches all whitespaces except those preceded by a backslash, '\'
    pattern = r"(?<!\\)\s+"
    return normalize_paths(re.split(pattern, arg[0])) if len(arg) == 1 else arg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--clang-format-versions",
        metavar="VERSIONS",
        help='single version or comma separated list of clang-format versions to try (e.g., "18" or "16,17,18")',
        default="18",
    )
    parser.add_argument(
        "--extensions",
        help="comma separated list of file extensions (default: {})".format(
            DEFAULT_EXTENSIONS
        ),
        default=DEFAULT_EXTENSIONS,
    )
    parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="run recursively over directories",
    )
    parser.add_argument("files", metavar="file", nargs="+")
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="disable output, useful for the exit code",
    )
    parser.add_argument(
        "-j",
        metavar="N",
        type=int,
        default=0,
        help="run N clang-format jobs in parallel" " (default number of cpus + 1)",
    )
    parser.add_argument(
        "--color",
        default="auto",
        choices=["auto", "always", "never"],
        help="show colored diff (default: auto)",
    )
    parser.add_argument(
        "-e",
        "--exclude",
        metavar="PATTERN",
        action="append",
        default=[],
        help="exclude paths matching the given glob-like pattern(s)"
        " from recursive search",
    )
    parser.add_argument(
        "--style", help="Formatting style to use (default: file)", default="file"
    )
    parser.add_argument(
        "-i",
        "--inplace",
        type=lambda x: bool(strtobool(x)),
        default=False,
        help="Just fix files (`clang-format -i`) instead of returning a diff",
    )

    args = parser.parse_args()

    # use default signal handling, like diff return SIGINT value on ^C
    # https://bugs.python.org/issue14229#msg156446
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        signal.SIGPIPE
    except AttributeError:
        # compatibility, SIGPIPE does not exist on Windows
        pass
    else:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    colored_stdout = False
    colored_stderr = False
    if args.color == "always":
        colored_stdout = True
        colored_stderr = True
    elif args.color == "auto":
        colored_stdout = sys.stdout.isatty()
        colored_stderr = sys.stderr.isatty()

    # Validate clang-format executables
    versions = [v.strip() for v in args.clang_format_versions.split(",") if v.strip()]
    if not versions:
        print_trouble(
            parser.prog, "No clang-format versions specified", use_colors=colored_stderr
        )
        return ExitStatus.TROUBLE

    # Check that at least one version is available
    any_version_available = False
    for version in versions:
        possible_executables = [
            "/clang-format/clang-format" + version,  # Containerized
            "clang-format-" + version,  # Local with version
            "clang-format" + version,  # Local with version (no dash)
        ]

        # For single version, add plain clang-format as fallback
        if len(versions) == 1:
            possible_executables.append("clang-format")

        for executable in possible_executables:
            try:
                subprocess.check_call([executable, str("--version")], stdout=DEVNULL)
                any_version_available = True
                break
            except (subprocess.CalledProcessError, OSError):
                continue

        if any_version_available:
            break

    if not any_version_available:
        print_trouble(
            parser.prog,
            "No working clang-format executable found for any of the specified versions: {}".format(
                ", ".join(versions)
            ),
            use_colors=colored_stderr,
        )
        return ExitStatus.TROUBLE

    retcode = ExitStatus.SUCCESS

    excludes = excludes_from_file(DEFAULT_CLANG_FORMAT_IGNORE)
    excludes.extend(split_list_arg(args.exclude))

    files = list_files(
        split_list_arg(args.files),
        recursive=args.recursive,
        exclude=excludes,
        extensions=args.extensions.split(","),
    )

    if not files:
        print_trouble(parser.prog, "No files found", use_colors=colored_stderr)
        return ExitStatus.TROUBLE

    if not args.quiet:
        versions = [
            v.strip() for v in args.clang_format_versions.split(",") if v.strip()
        ]
        if len(versions) > 1:
            print(
                "Using clang-format versions: %s (file is accepted if ANY version formats it correctly)"
                % ", ".join(versions)
            )
        else:
            print("Using clang-format version: %s" % versions[0])
        print("Processing %s files: %s" % (len(files), ", ".join(files)))

    njobs = args.j
    if njobs == 0:
        njobs = multiprocessing.cpu_count() + 1
    njobs = min(len(files), njobs)

    if njobs == 1:
        # execute directly instead of in a pool,
        # less overhead, simpler stacktraces
        it = (run_clang_format_diff_wrapper(args, file) for file in files)
        pool = None
    else:
        pool = multiprocessing.Pool(njobs)
        it = pool.imap_unordered(partial(run_clang_format_diff_wrapper, args), files)
    while True:
        try:
            outs, errs = next(it)
        except StopIteration:
            break
        except DiffError as e:
            print_trouble(parser.prog, str(e), use_colors=colored_stderr)
            retcode = ExitStatus.TROUBLE
            sys.stderr.writelines(e.errs)
        except UnexpectedError as e:
            print_trouble(parser.prog, str(e), use_colors=colored_stderr)
            sys.stderr.write(e.formatted_traceback)
            retcode = ExitStatus.TROUBLE
            # stop at the first unexpected error,
            # something could be very wrong,
            # don't process all files unnecessarily
            if pool:
                pool.terminate()
            break
        else:
            sys.stderr.writelines(errs)
            if outs == []:
                continue
            if not args.inplace:
                if not args.quiet:
                    print_diff(outs, use_color=colored_stdout)
                if retcode == ExitStatus.SUCCESS:
                    retcode = ExitStatus.DIFF

    return retcode


if __name__ == "__main__":
    sys.exit(main())
