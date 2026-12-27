"""Recognize literal directory operands only. Never evaluate shell code."""

import re
import shlex


def segments(command, windows=False):
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    if windows or re.search(r"[A-Za-z]:\\", command):
        lexer.escape = ""
    result = [[]]
    try:
        for token in lexer:
            if token and all(c in ";|&\n" for c in token):
                if result[-1]:
                    result.append([])
            else:
                result[-1].append(token)
    except ValueError:
        return []
    return [s for s in result if s]


def operands(tokens, shell):
    """Return (change-directory, paths) or reject ambiguous syntax."""
    verb = tokens[0].lower()
    changing = verb in ("cd", "set-location")
    powershell = shell == "powershell" or verb in ("new-item", "set-location")
    args = tokens[1:]
    paths = []
    end_options = False
    item_type = None
    name = None
    while args:
        token, *args = args
        key = token.lower()
        if re.fullmatch(r"[<>]+", token):
            if not args:
                raise ValueError
            # A descriptor immediately before a redirect is not an operand.
            if paths and paths[-1].isdigit():
                paths.pop()
            args = args[1:]
            continue
        if not end_options:
            if key == "--" and not powershell:
                end_options = True
                continue
            if changing and key == "/d" and shell != "bash":
                continue
            if powershell and key in (
                "-path",
                "-literalpath",
                "-itemtype",
                "-erroraction",
                "-ea",
                "-name",
            ):
                if not args or args[0].startswith("-"):
                    raise ValueError
                arg, *args = args
                if key == "-itemtype":
                    item_type = arg.lower()
                elif key in ("-path", "-literalpath"):
                    paths.append(arg)
                elif key == "-name":
                    name = arg
                continue
            if powershell and key in ("-force", "-verbose", "-passthru"):
                continue
            if verb == "mkdir" and not powershell:
                if token in ("-p", "-v", "-pv", "-vp", "--parents", "--verbose") or token.startswith(
                    "--mode="
                ):
                    continue
                if token in ("-m", "--mode"):
                    if not args:
                        raise ValueError
                    args = args[1:]
                    continue
            if token.startswith("-"):
                raise ValueError
        paths.append(token)
    if verb == "new-item" and item_type != "directory":
        if item_type is None:
            raise ValueError
        return False, []
    if name is not None:
        if verb != "new-item" or len(paths) > 1 or any(c in name for c in "/\\:"):
            raise ValueError
        paths = [(paths[0].rstrip("/\\") + "/" if paths else "") + name]
    if not paths or (changing and len(paths) != 1) or (verb == "new-item" and len(paths) > 1):
        raise ValueError
    if any(not p or any(c in p for c in "%$*?<>|\x60()") or (powershell and "," in p) for p in paths):
        raise ValueError
    return changing, paths
