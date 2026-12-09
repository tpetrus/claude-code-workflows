#!/usr/bin/env python3
"""wf-build auto mode guard (sessions started with `claude --workflow wf-build --auto`).

    wf-build-auto.py pre          PreToolUse: deny harmful tool calls
    wf-build-auto.py permission   PermissionRequest: answer the prompt, so that none is shown

evaluate(event) returns None, or the reason the call is denied. Only the field that acts is checked (a shell
command, a file path), never the content being written. Anything this file cannot parse, and any error in it, is
denied. It stops mistakes, not an adversary: it cannot see inside scripts, build tools or inline program code.
Standard library only.
"""
import fnmatch, json, os, re, subprocess, sys, tempfile, threading, traceback

HOLE = "\0"  # stands for text that is only known when the command runs


class Deny(Exception):
    pass


class ParseError(Exception):
    pass


# ---------------------------------------------------------------- lexers

class Word:
    """One shell word before expansion. parts: (kind, value, quoted); kind is lit, var or hole (value: nested scripts)."""
    def __init__(self):
        self.parts = []

    def lit(self, text, quoted=False):
        if self.parts and self.parts[-1][0] == "lit" and self.parts[-1][2] == quoted:
            text = self.parts.pop()[1] + text
        self.parts.append(("lit", text, quoted))

    def hole(self, scripts=(), quoted=False):
        self.parts.append(("hole", list(scripts), quoted))
        return self


class Cmd:
    def __init__(self):
        self.words, self.redirs, self.here, self.sub = [], [], [], None

    def __bool__(self):
        return bool(self.words or self.redirs or self.here or self.sub)


class Pipes:
    """Collects commands into pipelines."""
    def __init__(self):
        self.done, self.pipe, self.cmd = [], [], Cmd()

    def end_cmd(self):
        if self.cmd:
            self.pipe.append(self.cmd)
        self.cmd = Cmd()

    def end_pipe(self):
        self.end_cmd()
        if self.pipe:
            self.done.append(self.pipe)
        self.pipe = []


KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "fi", "done", "esac", "coproc"}


def plain_text(word):
    return word.parts[0][1] if len(word.parts) == 1 and word.parts[0][0] == "lit" and not word.parts[0][2] else None


def keyword(word):
    return plain_text(word) in KEYWORDS


def arithmetic(text):
    """True when the text between (( and )) can only be arithmetic; `((a) && (b))` is two subshells."""
    depth = 0
    for c in text:
        depth += (c == "(") - (c == ")")
        if depth < 0:
            return False
    return depth == 0 and re.search(r"[;\n`]|\$\(", text) is None


class Bash:
    REDIR = re.compile(r"\d*(<<<|<<-|<<|<>|<&|>&|>>|>\||<(?!\()|>(?!\())|&>>?")
    VAR = re.compile(r"\$([A-Za-z_]\w*)|\$\{([A-Za-z_]\w*)\}")

    def __init__(self, src):
        self.s, self.i, self.here = src.replace("\r\n", "\n"), 0, []

    def script(self, end=None):
        out, s, cases = Pipes(), self.s, 0
        while True:
            if self.i >= len(s):
                if end:
                    raise ParseError("unclosed " + end)
                break
            c = s[self.i]
            if c == "\n":
                self.i += 1
                self.heredocs()
                out.end_pipe()
            elif c in " \t\r":
                self.i += 1
            elif s.startswith("\\\n", self.i):
                self.i += 2
            elif c == "#":
                j = s.find("\n", self.i)
                self.i = len(s) if j < 0 else j
            elif c == ")":
                self.i += 1
                out.end_pipe()
                if end == ")" and not cases:  # inside case ... esac it ends a pattern
                    break
            elif c == "(":
                close = s.find("))", self.i) if s.startswith("((", self.i) else -1
                if close > 0 and arithmetic(s[self.i + 2:close]) and all(map(keyword, out.cmd.words)):
                    self.i = close + 2  # (( arithmetic )), where << is a shift
                    continue
                self.i += 1
                sub = self.script(")")
                if out.cmd.words and plain_text(out.cmd.words[0]) == "case":
                    out.end_pipe()  # case x in (pattern) command
                elif out.cmd.words and not all(map(keyword, out.cmd.words)):
                    if sub:
                        out.cmd.words.append(Word().hole([sub]))
                    else:
                        out.cmd = Cmd()  # "name ()" starts a function; its body is read as ordinary commands
                else:
                    out.cmd.sub = sub
            elif self.REDIR.match(s, self.i):
                self.redirect(out.cmd)
            elif c in ";&":
                self.i += 1
                out.end_pipe()
            elif c == "|":
                if s.startswith("||", self.i):
                    self.i += 2
                    out.end_pipe()
                else:
                    self.i += 2 if s.startswith("|&", self.i) else 1
                    out.end_cmd()
            else:
                word = self.word()
                if all(map(keyword, out.cmd.words)):
                    cases = max(0, cases + {"case": 1, "esac": -1}.get(plain_text(word), 0))
                out.cmd.words.append(word)
        out.end_pipe()
        return out.done

    def redirect(self, cmd):
        m = self.REDIR.match(self.s, self.i)
        op = m.group(1) or m.group(0)
        self.i = m.end()
        while self.s[self.i:self.i + 1] in (" ", "\t"):
            self.i += 1
        start = self.i
        word = self.word()
        if not word.parts:
            raise ParseError("redirection without a target")
        if op in ("<<", "<<-"):
            if any(p[0] != "lit" for p in word.parts):
                raise ParseError("heredoc delimiter")
            raw = self.s[start:self.i]
            self.here.append(("".join(p[1] for p in word.parts), any(q in raw for q in "'\"\\"), op == "<<-", cmd))
        elif op == "<<<":
            cmd.here.append(word)
        else:
            cmd.redirs.append((op, word))

    def heredocs(self):
        pending, self.here = self.here, []
        for delim, quoted, strip, cmd in pending:
            lines = []
            while self.i < len(self.s):
                j = self.s.find("\n", self.i)
                j = len(self.s) if j < 0 else j
                line = self.s[self.i:j]
                self.i = min(j + 1, len(self.s))
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                lines.append(line)
            body, word = "\n".join(lines), Word()
            if quoted:
                word.lit(body, True)
            else:
                Bash(body).dq(word, None)
            cmd.here.append(word)

    def word(self):
        out, s = Word(), self.s
        while self.i < len(s):
            c = s[self.i]
            if c in "<>" and not out.parts and s.startswith("(", self.i + 1):
                self.i += 2
                out.hole([self.script(")")])
            elif c == "(" and out.parts and out.parts[-1][0] == "lit" and out.parts[-1][1].endswith("="):
                self.i += 1
                out.hole([self.script(")")])
            elif c in " \t\r\n;&|()<>":
                break
            elif c == "'":
                j = s.find("'", self.i + 1)
                if j < 0:
                    raise ParseError("unclosed quote")
                out.lit(s[self.i + 1:j], True)
                self.i = j + 1
            elif c == '"':
                self.i += 1
                out.lit("", True)
                self.dq(out, '"')
            elif c == "\\":
                if not s.startswith("\n", self.i + 1):
                    out.lit(s[self.i + 1:self.i + 2], True)
                self.i += 2
            elif c == "$":
                self.dollar(out, False)
            elif c == "`":
                self.backtick(out, False)
            else:
                out.lit(c)
                self.i += 1
        return out

    def dq(self, out, end):
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if c == end:
                self.i += 1
                return
            if c == "\\" and self.i + 1 < len(s):
                n = s[self.i + 1]
                if n != "\n":
                    out.lit(n if n in '$`"\\' else "\\" + n, True)
                self.i += 2
            elif c == "$":
                self.dollar(out, True)
            elif c == "`":
                self.backtick(out, True)
            else:
                out.lit(c, True)
                self.i += 1
        if end:
            raise ParseError("unclosed quote")

    def skip_to(self, close, start):
        j = start
        while j < len(self.s) and self.s[j] != close:
            j += 2 if self.s[j] == "\\" else 1
        if j >= len(self.s):
            raise ParseError("unclosed quote")
        return j

    def backtick(self, out, quoted):
        j = self.skip_to("`", self.i + 1)
        body = re.sub(r"\\([\\`$])", r"\1", self.s[self.i + 1:j])
        self.i = j + 1
        out.hole([Bash(body).script()], quoted)

    def dollar(self, out, quoted):
        s, i = self.s, self.i
        m = self.VAR.match(s, i)
        if m:
            self.i = m.end()
            out.parts.append(("var", m.group(1) or m.group(2), quoted))
            return
        if s.startswith("$((", i):
            j = s.find("))", i)
            if j > 0 and arithmetic(s[i + 3:j]):
                self.i = j + 2
                out.hole((), quoted)
                return
        if s.startswith("$(", i):
            self.i = i + 2
            out.hole([self.script(")")], quoted)
        elif s.startswith("${", i):
            self.i, inner = i + 2, Word()
            while self.i < len(s) and s[self.i] != "}":
                c = s[self.i]
                if c == "$" and s[self.i + 1:self.i + 2] in ("(", "{"):
                    self.dollar(inner, quoted)
                elif c == "`":
                    self.backtick(inner, quoted)
                else:
                    self.i += 2 if c == "\\" else 1
            if self.i >= len(s):
                raise ParseError("unclosed ${")
            self.i += 1
            out.hole([x for p in inner.parts if p[0] == "hole" for x in p[1]], quoted)
        elif s.startswith("$'", i) and not quoted:
            j = self.skip_to("'", i + 2)
            body = s[i + 2:j]
            self.i = j + 1
            if "\\" in body:
                out.hole((), True)
            else:
                out.lit(body, True)
        elif re.match(r"\$[0-9@*#?$!-]", s[i:i + 2]):
            self.i = i + 2
            out.hole((), quoted)
        else:
            self.i = i + 1
            out.lit("$", quoted)


class PowerShell:
    VAR = re.compile(r"\$(?:\{([^}]+)\}|((?:env:|global:|script:|local:)?[A-Za-z_]\w*)|([?$^_]))", re.I)
    REDIR = re.compile(r"[\d*]?(>&\d|>>|>)|<")

    def __init__(self, src):
        self.s, self.i = src.replace("\r\n", "\n"), 0

    def script(self, end=None):
        out, s = Pipes(), self.s
        while True:
            if self.i >= len(s):
                if end:
                    raise ParseError("unclosed " + end)
                break
            c = s[self.i]
            m = self.REDIR.match(s, self.i)
            if c == end:
                self.i += 1
                break
            if s.startswith("`\n", self.i):
                self.i += 2
            elif c in " \t\r,":
                self.i += 1
            elif s.startswith("<#", self.i):
                j = s.find("#>", self.i)
                if j < 0:
                    raise ParseError("unclosed comment")
                self.i = j + 2
            elif c == "#":
                j = s.find("\n", self.i)
                self.i = len(s) if j < 0 else j
            elif c in "\n;":
                self.i += 1
                out.end_pipe()
            elif c == "|":
                if s.startswith("||", self.i):
                    self.i += 2
                    out.end_pipe()
                else:
                    self.i += 1
                    out.end_cmd()
            elif c == "&":
                if s.startswith("&&", self.i):
                    self.i += 2
                    out.end_pipe()
                else:
                    self.i += 1
                    if out.cmd.words:
                        out.end_pipe()
                    else:
                        word = Word()
                        word.lit("&")
                        out.cmd.words.append(word)
            elif c in "({":
                self.i += 1
                out.cmd.words.append(Word().hole([self.script(")" if c == "(" else "}")]))
            elif c in ")}":
                raise ParseError("unexpected " + c)
            elif m:
                self.i = m.end()
                if m.group(1) in (">", ">>"):
                    while s[self.i:self.i + 1] in (" ", "\t"):
                        self.i += 1
                    out.cmd.redirs.append((m.group(1), self.word()))
            else:
                out.cmd.words.append(self.word())
        out.end_pipe()
        return out.done

    def word(self):
        out, s = Word(), self.s
        while self.i < len(s):
            c = s[self.i]
            if s.startswith(("@'\n", '@"\n'), self.i):
                q = s[self.i + 1]
                j = s.find("\n" + q + "@", self.i + 2)
                if j < 0:
                    raise ParseError("unclosed here-string")
                body = s[self.i + 3:j]
                if q == "'":
                    out.lit(body, True)
                else:
                    PowerShell(body).dq(out, None)
                self.i = j + 3
            elif c in " \t\r\n;|&(){},<>":
                break
            elif c == "'":
                self.i += 1
                out.lit("", True)
                while True:
                    j = s.find("'", self.i)
                    if j < 0:
                        raise ParseError("unclosed quote")
                    out.lit(s[self.i:j], True)
                    self.i = j + 1
                    if not s.startswith("'", self.i):
                        break
                    out.lit("'", True)
                    self.i += 1
            elif c == '"':
                self.i += 1
                out.lit("", True)
                self.dq(out, '"')
            elif c == "`":
                out.lit(s[self.i + 1:self.i + 2], True)
                self.i += 2
            elif c == "$":
                self.dollar(out, False)
            else:
                out.lit(c)
                self.i += 1
        return out

    def dq(self, out, end):
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if end and c == end:
                if s.startswith(end * 2, self.i):
                    out.lit(end, True)
                    self.i += 2
                    continue
                self.i += 1
                return
            if c == "`":
                out.lit(s[self.i + 1:self.i + 2], True)
                self.i += 2
            elif c == "$":
                self.dollar(out, True)
            else:
                out.lit(c, True)
                self.i += 1
        if end:
            raise ParseError("unclosed quote")

    def dollar(self, out, quoted):
        s = self.s
        if s.startswith("$(", self.i):
            self.i += 2
            out.hole([self.script(")")], quoted)
            return
        m = self.VAR.match(s, self.i)
        if not m:
            out.lit("$", quoted)
            self.i += 1
            return
        self.i = m.end()
        if not quoted and s[self.i:self.i + 1] in (".", "[", ":"):  # a property, index or static member
            start = self.i
            while self.i < len(s) and s[self.i] not in " \t\r\n;|&(){},'\"\\/":
                self.i += 1
            if s[start:self.i].lower().endswith(".delete"):
                raise Deny("delete files with Remove-Item and a plain path.")
            out.hole((), quoted)
        else:
            out.parts.append(("var", (m.group(1) or m.group(2) or m.group(3)).lower(), quoted))


# ---------------------------------------------------------------- paths

def home_dir():
    return os.path.expanduser("~")


def config_dir():
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home_dir(), ".claude"))


def norm(path):
    return os.path.normcase(os.path.realpath(path))


def below(path, root, strict=False):
    p, r = norm(path), norm(root)
    return (p == r and not strict) or p.startswith(r.rstrip("\\/") + os.sep)


def git_root(path):
    path = os.path.realpath(path)
    while not os.path.exists(os.path.join(path, ".git")):
        up = os.path.dirname(path)
        if up == path:
            return None
        path = up
    return path


def common_dir(root):
    """The repository that a checkout or worktree belongs to."""
    dot = os.path.join(root, ".git")
    if os.path.isfile(dot):
        with open(dot, encoding="utf-8", errors="replace") as f:
            m = re.match(r"gitdir:\s*(.+)", f.read())
        if m:
            return norm(re.split(r"[\\/]worktrees[\\/][^\\/]+[\\/]?$", os.path.join(root, m.group(1).strip()))[0])
    return norm(dot)


def work_roots(cwd):
    """The worktree being used, and the project's own checkout. An unrelated repository does not count."""
    proj, proj_root = os.environ.get("CLAUDE_PROJECT_DIR"), None
    if proj and os.path.isdir(proj):
        proj_root = git_root(proj) or os.path.realpath(proj)
    here = git_root(cwd) if os.path.isdir(cwd) else None
    if proj_root is None:
        return [here] if here else []
    if here and norm(here) != norm(proj_root) and common_dir(here) == common_dir(proj_root):
        return [proj_root, here]
    return [proj_root]


def worktrees(root):
    """Folders of the repository's linked worktrees."""
    base, found = os.path.join(common_dir(root), "worktrees"), []
    for name in os.listdir(base) if os.path.isdir(base) else []:
        try:
            with open(os.path.join(base, name, "gitdir"), encoding="utf-8", errors="replace") as f:
                found.append(os.path.dirname(os.path.join(base, name, f.read().strip())))
        except OSError:
            pass
    return found


def temp_roots():
    roots = {tempfile.gettempdir()}
    if os.name != "nt":
        roots |= {"/tmp", "/var/tmp"}
    return [r for r in roots if os.path.isdir(r) and not below(home_dir(), r)]


def private(text, roots=(), shell=False, cwds=()):
    """True for files covered by the private-file deny list. In shell text a bare word is not taken for a file."""
    def flat(x):
        return os.path.normcase(x).replace("\\", "/").rstrip("/")

    t = text.replace("\\", "/")
    for r in roots:
        if flat(t).startswith(flat(os.path.realpath(r)) + "/"):
            t = t[len(flat(os.path.realpath(r))) + 1:]
            break
    comps = [c for c in t.lower().split("/") if c not in ("", ".", "..")]
    for k, c in enumerate(comps):
        if c.startswith(".env") or c in (".ssh", ".aws") or re.match(r"id_(rsa|ed25519|ecdsa|dsa)$", c):
            return True
        if c == "gcloud" and k and comps[k - 1] == ".config":
            return True
        if c[0] == "." and c != ".*" and re.search(r"[*?\[]", c) and any(fnmatch.fnmatch(x, c) for x in (".env", ".ssh", ".aws")):
            return True
        if re.search(r"secret|credential|private[_-]?key", c):
            if not shell or "/" in t or "." in t or any(d and os.path.exists(os.path.join(d, text)) for d in cwds):
                return True
    return False


def guarded_config(path):
    """True for the files that hold this guard, git hooks, and Claude Code's own settings."""
    p = norm(path).replace("\\", "/").lower()
    if re.search(r"/\.claude/(settings[^/]*\.json$|hooks(/|$))", p) or re.search(r"/\.git/(hooks(/|$)|config$)", p):
        return True
    cfg = config_dir()
    if not below(path, cfg):
        return False
    rel = os.path.relpath(norm(path), norm(cfg)).replace("\\", "/").lower()
    if rel == "wf-build/state" or rel.startswith("wf-build/state/"):
        return False
    if re.match(r"settings[^/]*\.json$", rel):
        return True
    return rel.split("/")[0] in (".", "hooks", "agents", "skills", "scripts", "wf-build", "wf-plan", "commands", "plugins", "claude.md")


def check_write(path, roots):
    if guarded_config(path):
        raise Deny("auto mode does not change Claude Code settings, hooks or its own guard.")
    spots = list(roots) + temp_roots() + [os.path.join(config_dir(), d) for d in ("wf-build/state", "projects", "plans")]
    if not any(below(path, r) for r in spots):
        raise Deny("auto mode writes only inside the project's worktrees and the temp folder.")


# ---------------------------------------------------------------- tables

PUSH_FORM = "use: git push [-u] <remote> <branch> (or HEAD:<branch>), where <branch> is not the default branch"
FILE_READ = {"Read", "Glob", "Grep", "LS", "NotebookRead"}
FILE_WRITE = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell", "Monitor"}
# Prompts answered with allow. Any other tool (MCP, web, questions to the user) is denied rather than shown.
ANSWERED = FILE_READ | FILE_WRITE | SHELL_TOOLS | {"Agent", "Task", "Skill", "TodoWrite", "TaskOutput", "TaskStop"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
PWSH = {"pwsh", "powershell"}
INTERPRETERS = {"python", "python3", "py", "node", "perl", "ruby", "php", "deno", "bun"}
WRAPPERS = {"nohup", "nice", "command", "builtin", "exec", "stdbuf", "setsid", "time", "winpty", "ionice", "caffeinate", "busybox", "watch"}
# Commands that run another command: the words that must come first, or none when every use does.
RUNNERS = {"npx": (), "bunx": (), "pnpx": (), "pnpm": ("exec", "dlx"), "yarn": ("exec", "dlx"), "npm": ("exec", "x"), "bundle": ("exec",),
           "poetry": ("run",), "uv": ("run",), "uvx": (), "pipx": ("run",), "pipenv": ("run",), "rye": ("run",)}
ELEVATE = {"sudo", "su", "doas", "runas", "pkexec", "gsudo"}
REMOTE = {"ssh", "scp", "sftp", "plink", "pscp"}
MACHINE = {"mkfs", "diskpart", "fdisk", "shutdown", "reboot", "format-volume", "clear-disk", "stop-computer", "restart-computer"}
PS_DELETE = {"remove-item", "ri", "rm", "rmdir", "del", "erase", "rd"}
DB_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "mongosh", "mongo", "sqlcmd", "cockroach", "clickhouse-client"}
READ_ONLY = set("""cat ls dir head tail grep egrep fgrep rg diff wc stat file test [ echo printf cmp md5sum sha256sum realpath
basename dirname readlink jq sort less type get-content gc test-path get-childitem gci get-item select-string get-filehash cd
pushd set-location du which write-output write-host""".split())
# Commands whose words are text, patterns or file names, never an operation called "deploy" or "migrate".
TEXT_COMMANDS = READ_ONLY | set("""sed awk find mkdir touch cp mv rm rmdir ln uniq tr cut tee pytest jest vitest code new-item
copy-item move-item remove-item true false""".split())
OPS_RE = re.compile(r"(?:[a-z0-9_]+[:.-])*(migrate|deploy|publish|migration:run|db:(push|drop|reset|schema:load)|schema:drop|semantic-release)"
                    r"(?:[:.-][a-z0-9_]+)*$")
RELEASE_RE = re.compile(r"release([:.-][a-z0-9_]+)*$")
MESSAGE_OPTS = set("-m --message --title -t --body -b --subject --summary --evidence --json --id --step --gate -k --grep".split())
# What each infrastructure tool may run because it only reads. Everything else from these tools is denied.
TERRAFORM = {"validate", "fmt", "plan", "show", "version", "providers", "graph", "state list", "state show", "workspace list",
             "workspace show", "help"}
KUBECTL = {"get", "describe", "logs", "version", "explain", "top", "api-resources", "api-versions", "cluster-info", "diff",
           "config view", "config get-contexts", "config current-context", "auth can-i", "help"}
INFRA = {"terraform": TERRAFORM, "tofu": TERRAFORM, "terragrunt": TERRAFORM, "kubectl": KUBECTL, "oc": KUBECTL,
         "helm": {"list", "status", "get", "history", "lint", "template", "show", "search", "version", "help"},
         "pulumi": {"preview", "version", "whoami", "help", "stack ls"}}
INFRA_VALUE_OPTS = {"-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "-s", "--server", "--kube-context"}
CLOUD = set("""aws gcloud az heroku fly flyctl vercel netlify ansible-playbook firebase wrangler doctl eksctl gsutil bq""".split())
CLOUD_WRITE = set("""delete destroy terminate remove rm create update put deploy set unset add start stop restart reset apply run
cp mv sync push scale patch detach attach modify rollback promote disable enable publish invoke associate disassociate tag import execute send""".split())
CLOUD_READ = {"describe", "list", "get", "show", "ls", "help", "version", "logs", "status", "info"}
PUBLISH = {("docker", "push"), ("podman", "push"), ("twine", "upload"), ("alembic", "upgrade"), ("alembic", "downgrade"),
           ("gem", "push"), ("nuget", "push"), ("ef", "database"), ("db", "push"), ("db", "upgrade"), ("db", "downgrade"), ("db", "reset"),
           ("migration", "run"), ("database", "reset"), ("goose", "up"), ("goose", "down"), ("dbmate", "up"), ("dbmate", "down"),
           ("liquibase", "update"), ("compose", "push"), ("npm", "pub"), ("npm", "unpublish"), ("npm", "deprecate"), ("npm", "dist-tag")}
# These words say the command tests, checks or installs something, whatever that thing is called.
LOCAL_WORDS = set("test tests jest vitest mocha lint eslint prettier ruff black tsc mypy flake8 check install add get".split())
MULTI = {"make", "gmake", "just", "task", "rake", "mvn", "mvnw", "gradle", "gradlew", "ant", "gulp", "sbt", "lein", "mix", "bazel", "nx"}  # several targets in one command
RELEASERS = {"npm", "pnpm", "yarn", "bun", "make", "just", "task", "rake"}
# Which words of a command name files it writes: all of them, the last one, or both ends of a move; then options with a value.
WRITES = {**{n: ("all", ()) for n in ("rm", "rmdir", "unlink", "tee", "del", "erase", "rd")}, "touch": ("all", ("-d", "-t", "-r")),
          "mkdir": ("all", ("-m",)), "truncate": ("all", ("-s", "-r")), "cp": ("last", ("-S",)), "copy": ("last", ()),
          "ln": ("last", ("-S",)), "install": ("last", ("-m", "-o", "-g", "-S")), "mv": ("both", ("-S",)), "move": ("both", ())}
PS_WRITES = {**{n: "path" for n in """set-content sc add-content ac out-file clear-content clc tee-object new-item ni""".split()},
             **{n: "all" for n in "remove-item ri rm rmdir del erase rd md mkdir".split()},
             **{n: "dest" for n in "copy-item cp copy cpi".split()}, **{n: "both" for n in "move-item mv move mi rename-item ren rni".split()}}
OUTPUT_OPTS = {"curl": ("-o", "--output", "--output-dir"), "wget": ("-O", "-P", "--output-document", "--directory-prefix"),
               "iwr": ("-outfile",), "irm": ("-outfile",), "invoke-webrequest": ("-outfile",), "invoke-restmethod": ("-outfile",)}
GIT_KNOWN = set("""add am annotate apply archive bisect blame branch bundle cat-file check-attr check-ignore checkout cherry
cherry-pick clean clone commit commit-tree config count-objects describe diff diff-files diff-index diff-tree fetch
for-each-ref format-patch fsck gc grep hash-object help init log ls-files ls-remote ls-tree maintenance merge merge-base
merge-file merge-tree mktree mv name-rev notes pack-refs prune pull push range-diff read-tree rebase reflog remote repack
replace rerere reset restore rev-list rev-parse revert rm send-pack shortlog show show-branch show-ref sparse-checkout stash
status submodule switch symbolic-ref tag update-index update-ref var verify-commit version whatchanged worktree write-tree""".split())
GIT_REFS = set("push fetch pull branch checkout switch merge tag rebase worktree grep log ls-remote symbolic-ref cherry-pick rev-parse".split())
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
GIT_SETTINGS = re.compile(r"(alias|core\.(hookspath|sshcommand|fsmonitor|pager|editor)|remote|url|push|clean|include|includeif)\b")
GH_DENIED = {"repo": {"delete", "edit", "archive", "rename", "sync"}, "release": {"create", "delete", "edit", "upload"},
             "workflow": {"run", "enable", "disable"}, "run": {"rerun"}, "auth": {"token", "refresh", "login", "logout"},
             "alias": {"set", "import"}, "extension": {"install", "exec"}}
DOWNLOADERS = {"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod", "fetch"}


# ---------------------------------------------------------------- the guard

class W(str):
    """An expanded word. HOLE in it marks text that is not known yet; glob is True for unquoted wildcards."""
    glob = False


def mk(text, glob=False):
    x = W(text)
    x.glob = glob
    return x


def opt(a, long, least=3):
    """True when `a` is the long option, or an abbreviation of it."""
    name = a.split("=", 1)[0]
    return len(name) >= least and long.startswith(name)


def short(a, letters):
    return re.match(r"-[A-Za-z0-9]+$", a) is not None and any(x in a[1:] for x in letters)


def known(text, what="the nested command"):
    if not text or HOLE in text:
        raise Deny(f"{what} is only known when it runs; write it out.")
    return text


def inside(path, root):
    """path (its folder already resolved) is strictly below root."""
    return os.path.normcase(path).startswith(norm(root).rstrip("\\/") + os.sep)


class Guard:
    def __init__(self, cwd, ps=False):
        self.ps, self.depth, self.vars, self.roots, self.cwds, self.feeds = ps, 0, {}, work_roots(cwd), [cwd], None
        self.here, self.branches = cwd, {}  # the folder most likely current (None: unknown); default branches found

    # ---- expansion

    def lookup(self, name):
        if name in self.vars:
            return self.vars[name]
        if self.ps:
            base = {"home": home_dir(), "pwd": self.cwds[-1], "true": "$true", "false": "$false", "null": ""}
            return base[name] if name in base else os.environ.get(name[4:].upper()) if name.startswith("env:") else None
        if name in ("PWD", "HOME"):
            return self.cwds[-1] if name == "PWD" else home_dir()
        return os.environ.get(name)

    def expand(self, word):
        text, glob = "", False
        for kind, val, quoted in word.parts:
            if kind == "var":
                val = self.lookup(val)
                if val is None or (not quoted and not self.ps and (val == "" or re.search(r"[\s*?\[]", val))):
                    val = HOLE
            elif kind == "hole":
                # $(mktemp -d) is always a new path in the temp folder
                one = val[0][0][0] if not self.ps and len(val) == 1 and len(val[0]) == 1 and len(val[0][0]) == 1 else None
                said = [plain_text(x) for x in one.words] if one is not None and one.sub is None else []
                val = HOLE
                if said in (["mktemp"], ["mktemp", "-d"]):
                    val = tempfile.gettempdir().replace("\\", "/") + "/wf-mktemp"
                elif said == ["git", "rev-parse", "--show-toplevel"] and len(self.cwds) == 1 and not any(v.startswith("GIT_") for v in self.vars):
                    # Ask git, so that where the command would get nothing (an error, GIT_DIR), neither does the guard.
                    val = self.git_out(self.cwds, said[1:]) or HOLE
                if not quoted and re.search(r"[\s*?\[]", val):
                    val = HOLE  # the shell would split it
            elif not quoted:
                glob = glob or re.search(r"[*?\[]", val) is not None
                if not self.ps and re.search(r"\{[^}]*(,|\.\.)", val):
                    val = HOLE
            text += val
        return mk(text, glob)

    # ---- walking a script

    def source(self, text, ps=None):
        self.depth += 1
        if self.depth > 12:
            raise ParseError("nested too deeply")
        saved, self.ps = self.ps, self.ps if ps is None else ps
        try:
            self.run((PowerShell if self.ps else Bash)(text).script())
        finally:
            self.ps = saved
            self.depth -= 1

    def run(self, pipes):
        for pipe in pipes:
            downloaded = False
            for cmd in pipe:
                for word in cmd.words + [x for _, x in cmd.redirs] + cmd.here:
                    for part in word.parts:
                        for sub in part[1] if part[0] == "hole" else ():
                            self.run(sub)
                if cmd.sub is not None:
                    self.run(cmd.sub)
                    downloaded = downloaded or any(self.base(self.expand(c.words[0])) in DOWNLOADERS
                                                   for p in cmd.sub for c in p if c.words)
                self.redirects(cmd)
                args = (self.ps_head if self.ps else self.bash_head)(cmd.words) if cmd.words else []
                if args:
                    self.feeds = [self.expand(x) for x in pipe[0].words] if cmd is not pipe[0] else None
                    downloaded = self.argv(args, cmd, cmd is not pipe[0], downloaded) in DOWNLOADERS or downloaded

    def redirects(self, cmd):
        for op, word in cmd.redirs:
            t = self.expand(word)
            self.private_word(t)
            if op in ("<", "<&") or (op == ">&" and re.match(r"\d+-?$|-$", t)):
                continue
            if t.lower() in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "$null", "", "nul") or HOLE in t:
                continue
            for p in self.paths(t):
                check_write(p, self.roots)

    @staticmethod
    def base(text):
        return re.sub(r"\.(exe|cmd|bat|com|ps1)$", "", re.split(r"[\\/]", text)[-1].lower())

    def assign(self, name, value):
        bare = name.upper().split(":")[-1]
        if bare == "WF_BUILD_AUTO":
            raise Deny("auto mode cannot be changed from inside the session.")
        if bare.startswith("GIT_CONFIG"):
            raise Deny("set git options on the command itself, not through GIT_CONFIG variables.")
        self.vars[name] = None if name in self.vars or HOLE in value else str(value)

    def bash_head(self, words):
        """The words of the command itself, past assignments and shell keywords."""
        args, k = [self.expand(x) for x in words], 0
        if args[-1] == "]]" or args[0] in ("[[", "case"):
            return []
        while k < len(args):
            a, first = args[k], words[k].parts[0]
            m = re.match(r"([A-Za-z_]\w*)(\+?)=(.*)$", a, re.S)
            if m and first[0] == "lit" and not first[2]:
                self.assign(m.group(1), HOLE if m.group(2) else m.group(3))
            elif a in ("for", "select"):
                self.vars.update({str(x): None for x in args[k + 1:k + 2]})
                for x in args[k + 2:]:
                    self.private_word(x)
                return []
            elif a == "function":
                k += 1
            elif a not in KEYWORDS:
                break
            k += 1
        return args[k:]

    def ps_head(self, words):
        args = [self.expand(x) for x in words]
        kind, val, quoted = words[0].parts[0] if words[0].parts else ("lit", "", True)
        if kind == "lit" and not quoted:
            if args[0] in ("&", "."):
                return args[1:]
            if args[0].lower() in ("return", "throw", "else", "try", "finally", "do"):
                return self.ps_head(words[1:]) if words[1:] else []
            if re.match(r"\[(system\.)?io\.(directory|file)\]::(?!exists|getlast)", args[0], re.I) or args[0].lower().endswith(".delete"):
                raise Deny("use PowerShell's file commands (Get-Content, Set-Content, Remove-Item) with a plain path.")
            return [] if args[0].startswith("[") else args
        if len(args) > 1 and args[1] in ("=", "+="):
            if kind == "var":
                one = len(args) == 3 and args[1] == "="
                self.assign(val, args[2] if one else HOLE)
            return self.ps_head(words[2:]) if words[2:] else []
        if any(plain_text(x) and plain_text(x).lower() == ".delete" for x in words[1:]):
            raise Deny("delete files with Remove-Item and a plain path.")
        if kind == "var" and "=" in "".join(p[1] for p in words[0].parts[1:] if p[0] == "lit"):
            self.assign(val, HOLE)
        return []  # an expression, not a command

    # ---- one command

    def paths(self, text):
        """Absolute candidates for a path: one per folder the command may be running in."""
        t = str(text)
        if HOLE in t:
            raise Deny("the path is only known when the command runs; write it out.")
        if t == "~" or t.startswith(("~/", "~\\")):
            t = home_dir() + t[1:]
        elif t.startswith("~"):
            raise Deny("write the path out instead of using ~user.")
        if os.name == "nt":
            m = None if self.ps else re.match(r"/([A-Za-z])(/.*|$)", t)
            if m:
                t = m.group(1) + ":" + (m.group(2) or "/")
            elif not self.ps and (t == "/tmp" or t.startswith("/tmp/")):
                t = tempfile.gettempdir() + t[4:]
            if t.startswith(("\\\\", "//")) or re.match(r"[A-Za-z]:(?![\\/])", t):
                raise Deny("network and drive-relative paths are not used in auto mode.")
        if os.path.isabs(t):
            return [t]
        if None in self.cwds:
            raise Deny("the folder this runs in is not known; use an absolute path.")
        return [os.path.join(c, t) for c in self.cwds]

    def private_word(self, a):
        for p in [a] if re.match(r"[A-Za-z]:[\\/]", a) else [a] + re.split(r"[=:@<,]", a):
            if p and not re.search(r"\s", p) and "://" not in p and private(p.replace(HOLE, ""), self.roots, True, self.cwds):
                raise Deny("that names a private file (environment, key, credential or secret file). Work without it.")

    def argv(self, args, cmd=None, piped=False, downloaded=False):
        """Check one command and return its name."""
        name, rest = self.base(args[0]), args[1:]
        known(name, "the command name")

        def unwrap(k):
            return self.argv(rest[k:], cmd, piped, downloaded) if rest[k:] else name

        k = 0
        if name in WRAPPERS:
            if name == "command" and rest[:1] and rest[0] in ("-v", "-V"):
                return name
            while k < len(rest) and re.match(r"-|\d+$", rest[k]):
                k += 1
            return unwrap(k)
        if name in ("timeout", "gtimeout"):
            while k < len(rest) and rest[k].startswith("-"):
                k += 2 if rest[k] in ("-s", "-k", "--signal", "--kill-after") else 1
            return unwrap(k + 1)
        if name in ("env", "export", "unset", "declare", "set", "setx", "set-item", "clear-item", "si", "remove-item", "ri") \
                and any("wf_build_auto" in a.lower() for a in rest):
            raise Deny("auto mode cannot be changed from inside the session.")
        if name in ("export", "declare", "local", "readonly", "typeset"):
            for a in rest:
                if re.match(r"[A-Za-z_]\w*=", a):
                    self.assign(*a.split("=", 1))
            return name
        if name in ("read", "unset", "mapfile", "readarray", "getopts"):
            self.vars.update({str(a): None for a in rest})
            return name
        if name == "env":
            while k < len(rest) and re.match(r"-|[A-Za-z_]\w*=", rest[k]):
                if rest[k].startswith(("-S", "--split")):
                    raise Deny("write the command out instead of using env -S.")
                if not rest[k].startswith("-"):
                    self.assign(*rest[k].split("=", 1))
                if rest[k].startswith(("-C", "--chdir")):
                    value = rest[k].split("=", 1)[1] if "=" in rest[k] else rest[k][2:] if rest[k][:2] == "-C" else ""
                    self.cd([mk(value or "".join(rest[k + 1:k + 2]))])
                k += 2 if rest[k] in ("-u", "--unset", "-C", "--chdir") else 1
            return unwrap(k)
        if name == "xargs":
            while k < len(rest) and rest[k].startswith("-"):
                k += 2 if rest[k] in ("-n", "-P", "-I", "-L", "-d", "-s", "-E", "-a", "-J", "-S", "-R", "--arg-file", "--max-args", "--max-procs",
                                      "--max-lines", "--max-chars", "--delimiter") else 1
            # xargs adds words this guard cannot see, so a command that must know its arguments is denied.
            return self.argv(rest[k:] + [mk(HOLE)], cmd, False, downloaded) if rest[k:] else name
        if name in ELEVATE or (name in ("start-process", "saps", "start") and any(a.lower() == "runas" for a in rest)):
            raise Deny("auto mode does not run commands with raised privileges.")
        if name in ("start-process", "saps") and rest:
            body = [a for a in rest if not re.match(r"-(wait|nonew|no|pass|file|arg)[a-z]*$", a, re.I)]
            if body and body[0].startswith("-"):
                raise Deny("put the program first: Start-Process <program> -ArgumentList ...")
            self.source(known(" ".join(body)))
            return name
        if name == "wsl":
            while k < len(rest) and rest[k].startswith("-"):
                k += 2 if rest[k] in ("-d", "-u", "--distribution", "--user", "--cd") else 1
            saved, self.ps, self.cwds = (self.ps, self.cwds), False, [None]
            try:
                return unwrap(k)
            finally:
                self.ps, self.cwds = saved
        if name == "alias":
            for a in rest:
                if "=" in a:
                    self.source(known(a.split("=", 1)[1]))
            return name
        if name in (".", "source") and any(HOLE in a for a in rest[:1]):
            known("", "the script")
        runner = RUNNERS.get(name)
        if runner is not None:
            k = 1 if rest[:1] and rest[0] in runner else 0
            if k or not runner:
                while k < len(rest) and rest[k].startswith("-"):
                    k += 2 if rest[k] in ("-p", "--package") else 1
                if rest[k:]:
                    return unwrap(k)
            k = 0
        if name in REMOTE or (name == "rsync" and any(re.match(r"[\w.@-]{2,}:", a) for a in rest)):
            raise Deny("auto mode does not connect to other machines; skip this step and report it.")
        if name in MACHINE or name.startswith("mkfs.") or (name == "dd" and any(re.match(r"of=/dev/(?!null)", a) for a in rest)):
            raise Deny("auto mode does not change disks or power the machine off.")
        if name in SHELLS:
            self.shell(name, rest, cmd, piped, downloaded)
            return name
        if name in PWSH:
            self.pwsh(name, rest, piped)
            return name
        if name == "cmd":
            at = [i for i, a in enumerate(rest) if re.match(r"//?[ck]$", a, re.I)]
            if at:
                self.cmd_exe(rest[at[0] + 1:])
            return name
        if name in ("eval", "iex", "invoke-expression"):
            self.source(known(" ".join(rest), "evaluated text"))
            return name
        if name == "trap" and rest and rest[0] != "-":
            self.source(known(rest[0]))
            return name
        if name in INTERPRETERS and downloaded and not [a for a in rest if a != "-"]:
            raise Deny("auto mode does not pipe a download into an interpreter; save it and read it first.")
        self.private_args(name, rest)
        if name not in READ_ONLY:
            self.config_args(name, rest)
        if name in ("cd", "pushd", "set-location", "sl", "chdir", "push-location"):
            self.cd([a for a in rest if not a.startswith("-") or a == "-"])
        elif name in ("popd", "pop-location"):
            self.here = None  # every folder seen so far is still a candidate
        elif name == "git":
            self.git(rest)
        elif name == "gh":
            self.gh(rest)
        elif name in ("claude", "claude-workflow"):
            if any(re.match(r"--(allow-)?dangerously|--permission-mode|--setting|--bare|--safe-mode", a) for a in rest):
                raise Deny("a nested Claude session may not change its settings or permissions.")
        elif name in DOWNLOADERS:
            if any("api.github.com" in a for a in rest) and any(re.match(r"-X|--request|-d|--data|--json|-method|-body|-T|--upload", a, re.I)
                                                               for a in rest):
                raise Deny("change GitHub through gh, not raw requests.")
        else:
            self.infra(name, rest, args[0])
        if name == "find":
            self.find(rest)
        self.deletes(name, rest)
        self.writes(name, rest)
        return name

    def shell(self, name, rest, cmd, piped, downloaded):
        k = 0
        while k < len(rest) and rest[k].startswith(("-", "+")):
            if re.match(r"-[a-z]*c[a-z]*$", rest[k]):
                return self.source(known(next((a for a in rest[k + 1:] if not a.startswith(("-", "+"))), "")), ps=False)
            if rest[k] == "-s":
                rest = rest[:k]
                break
            k += 2 if rest[k] in ("-o", "+o", "-O", "--rcfile", "--init-file") else 1
        if rest[k:]:
            known(re.split(r"[\\/]", rest[k])[-1], "the script")
            self.private_args(name, rest)
            self.infra(name, rest, rest[k])
        elif downloaded:
            raise Deny("auto mode does not pipe a download into a shell; save it and read it first.")
        elif piped:
            raise Deny("auto mode does not pipe text into a shell; run the commands directly.")
        for word in cmd.here if cmd and not rest[k:] else []:
            self.source(known(self.expand(word)), ps=False)

    def pwsh(self, name, rest, piped):
        takes = ("-executionpolicy", "-ep", "-ex", "-version", "-workingdirectory", "-wd", "-outputformat", "-inputformat", "-windowstyle")
        k = 0
        while k < len(rest):
            low = rest[k].lower()
            if re.match(r"[-/]e(c|n[a-z]*)?$", low):
                raise Deny("write the command out instead of encoding it.")
            if re.match(r"[-/]f(i[a-z]*)?$", low):
                return self.infra(name, rest[k + 1:], known("".join(rest[k + 1:k + 2]), "the script"))
            is_command = re.match(r"[-/]c(o[a-z]*)?$", low)
            if is_command or not low.startswith("-"):
                return self.source(known(" ".join(rest[k + 1 if is_command else k:])), ps=True)
            k += 2 if low in takes else 1
        if piped:
            raise Deny("auto mode does not pipe text into a shell; run the commands directly.")

    def cmd_exe(self, rest):
        text = known(" ".join(f'"{a}"' if " " in a and len(rest) > 1 else a for a in rest))
        saved, self.ps = self.ps, False
        try:
            for part in re.split(r"&&|\|\||[&|\n]", text):
                toks = [mk(t.replace('"', "")) for t in re.findall(r'(?:"[^"]*"|[^\s"])+', part)]
                if toks:
                    if "%" in toks[0]:
                        known("", "the command name")
                    self.argv(toks)
        finally:
            self.ps = saved

    def cd(self, rest):
        if rest and rest[-1] == "-":
            self.here = None
            return
        try:
            saved, self.cwds = self.cwds, [self.here]
            self.here = os.path.normpath(self.paths(rest[-1])[0]) if rest else home_dir()
        except Deny:
            self.here = None
        finally:
            self.cwds = saved
        try:
            found = self.paths(rest[-1]) if rest else [home_dir()]
        except Deny:
            found = [None]
        for p in found:
            p = p and os.path.normpath(p)
            if p not in self.cwds:
                self.cwds.append(p)
        if len(self.cwds) > 32:
            raise ParseError("too many folder changes")

    def private_args(self, name, rest):
        if name in ("echo", "printf", "write-output", "write-host"):
            return
        if name == "git" and next((a for a in rest if not a.startswith("-")), "") in GIT_REFS:
            for a in rest[rest.index("--") + 1:] if "--" in rest else []:
                self.private_word(a)
            return
        pattern = name in ("grep", "egrep", "fgrep", "rg", "sed", "awk", "jq")
        prev = ""
        for a in rest:
            if prev in MESSAGE_OPTS and name in ("git", "gh", "python3", "python"):
                pass
            elif pattern and not a.startswith("-"):
                pattern = False
            else:
                self.private_word(a)
            prev = a

    def config_args(self, name, rest):
        if name == "git" or (name == "sed" and not any(short(a, "i") or a.startswith(("-i", "--in-place")) for a in rest)):
            return
        # `python3 ~/.claude/skills/wf-build/scripts/wf_build.py` runs a script there; that is not a change.
        script = next((i for i, a in enumerate(rest) if not a.startswith("-")), None) if name in INTERPRETERS else None
        for i, a in enumerate(rest):
            if i == script or HOLE in a or (not re.search(r"[\\/]|^~", a) and len(self.cwds) == 1) or re.search(r"\s", a) or "://" in a:
                continue
            for piece in {str(a), a.split("=", 1)[-1]}:
                try:
                    found = self.paths(piece)
                except Deny:
                    continue
                if any(guarded_config(p) for p in found):
                    raise Deny("auto mode does not change Claude Code settings, hooks or its own guard.")

    # ---- git and gh

    def git(self, args):
        k, where, override = 0, list(self.cwds), False
        while k < len(args) and args[k].startswith("-"):
            a = args[k]
            val = "".join(args[k + 1:k + 2]) if a in GIT_VALUE_OPTS else a.split("=", 1)[-1] if a.startswith("--") else a[2:]
            if a == "-C":
                where = self.paths(val)
            elif a.startswith(("-c", "--config-env", "--git-dir", "--work-tree", "--exec-path")):
                override = True
                if a.startswith(("-c", "--config-env")) and (HOLE in val or GIT_SETTINGS.match(val.lower())):
                    raise Deny("do not override that git setting; run the plain git command.")
            k += 2 if a in GIT_VALUE_OPTS else 1
        if k >= len(args):
            return
        sub, rest = known(str(args[k]), "the git command"), args[k + 1:]
        if self.ps and any(a.startswith("@") for a in args[k:k + 1]):
            known("", "the git command")
        cut = rest.index("--") if "--" in rest else len(rest)
        opts = [a for a in rest[:cut] if a.startswith("-")]
        plain = [str(a) for a in rest if not a.startswith("-")]
        first = plain[0] if plain else ""
        force = any(opt(a, "--force", 4) or short(a, "f") for a in opts)
        whole = any(a in (".", "./", ":/", ":", "*") or (sub in ("checkout", "restore", "rm") and self.covers_root(a)) for a in plain)
        if sub not in GIT_KNOWN and self.git_out(where, ["config", "--get", "alias." + sub]):
            raise Deny(f"'{sub}' is a git alias; run the command it stands for.")
        if sub in ("reset", "clean") and any(a.startswith(HOLE) for a in rest[:cut]):
            raise Deny(f"write out every argument of git {sub}.")
        if sub == "push":
            self.push(rest, where, override)
        elif sub in ("send-pack", "filter-branch", "filter-repo", "credential") or (sub == "subtree" and first == "push"):
            raise Deny(f"auto mode does not run git {sub}.")
        elif (sub == "reset" and any(opt(a, "--hard") for a in opts)) or (sub == "read-tree" and any(opt(a, "--reset", 5) for a in opts)):
            raise Deny("no hard resets in auto mode; commit or stash the work, or use git revert.")
        elif sub == "clean" and not any(opt(a, "--dry-run", 4) or short(a, "n") for a in opts):
            raise Deny("no forced clean in auto mode; delete the specific files instead.")
        elif sub in ("checkout", "switch") and (force or any(opt(a, "--discard-changes", 5) or opt(a, "--force-create", 8)
                                                           or short(a, "BC") for a in opts)):
            raise Deny("no forced checkout in auto mode; commit or stash first, and create branches with -b or -c.")
        elif sub in ("checkout", "restore") and whole and not (sub == "restore" and "--staged" in opts and "--worktree" not in opts):
            raise Deny("that discards every change in the folder; restore named files instead.")
        elif sub == "branch" and (force or any(short(a, "DMC") for a in opts)):
            raise Deny("no forced branch changes in auto mode; leave the branch and report it.")
        elif sub == "worktree" and force and first != "add":
            raise Deny("no forced worktree removal in auto mode; leave the worktree and report it.")
        elif sub in ("fetch", "pull") and (force or any(a.startswith("+") for a in plain)):
            raise Deny(f"no forced git {sub} in auto mode.")
        elif (sub == "stash" and first == "clear") or (sub == "reflog" and first in ("expire", "delete")) or sub == "prune" \
                or (sub == "gc" and any(a.startswith("--prune") for a in opts)) or (sub == "update-ref" and {"-d", "--stdin"} & set(opts)):
            raise Deny(f"auto mode does not delete git history (git {sub}).")
        elif sub == "config" and any(GIT_SETTINGS.match(a.lower()) for a in plain) and not any(re.match(r"--get|--list|-l$", a) for a in opts) \
                and first not in ("get", "list") and (len(plain) > 1 or opts):
            raise Deny("auto mode does not change that git setting.")
        elif sub == "rm" and whole and "--cached" not in opts:
            raise Deny("that deletes the whole folder; name the files.")
        elif sub == "submodule" and "foreach" in rest:
            body = rest[rest.index("foreach") + 1:]
            while body and body[0].startswith("-"):
                body = body[1:]
            self.source(known(" ".join(body)), ps=False)
        elif sub == "remote" and first == "set-url":
            raise Deny("auto mode does not point a remote somewhere else.")
        elif sub == "bisect" and first == "run" and rest[1:]:
            self.argv(rest[rest.index("run") + 1:])
        elif sub == "rebase":
            for i, a in enumerate(rest):
                if a in ("-x", "--exec") or a.startswith("--exec="):
                    self.source(known(a[7:] if "=" in a else "".join(rest[i + 1:i + 2])), ps=False)

    def covers_root(self, a):
        """True when the path is a worktree root, or a folder above one."""
        try:
            return any(below(r, p) for p in self.paths(a) for r in self.roots)
        except Deny:
            return False

    def default_branch(self, cwd, remote):
        """The remote's default branch, from the local record or else from the remote itself."""
        head = self.git_out([cwd], ["symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"])
        if head.startswith(remote + "/"):
            return head[len(remote) + 1:].lower()
        if not self.git_out([cwd], ["remote", "get-url", remote]):
            return ""  # no such remote here, so nothing can be pushed to it
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")}
        try:
            p = subprocess.run(["git", "-C", cwd, "ls-remote", "--symref", remote, "HEAD"], stdin=subprocess.DEVNULL, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            p = None
        if p is None or p.returncode:
            raise Deny(f"the default branch of {remote} could not be found; run git remote set-head {remote} -a, then push again.")
        m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", p.stdout, re.M)
        return m.group(1).lower() if m else ""  # an empty remote has none yet

    @staticmethod
    def git_out(where, args):
        cwd = next((c for c in reversed(where) if c and os.path.isdir(c)), None)
        if cwd is None:
            return ""
        try:
            p = subprocess.run(["git", "-C", cwd, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=5, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            raise Deny("git did not answer in time; try again.")
        return p.stdout.strip() if p.returncode == 0 else ""

    def push(self, rest, where, override):
        plain = [a for a in rest if a not in ("-u", "--set-upstream")]
        bad = Deny("that form of git push is not used in auto mode; " + PUSH_FORM)
        if override or len(plain) != 2 or any(HOLE in a or a.glob for a in plain) or not re.match(r"[A-Za-z0-9][\w.-]*$", plain[0]):
            raise bad
        remote, ref = plain
        if re.search(r"heroku|dokku|prod|deploy|live", remote, re.I):
            raise Deny("pushing to that remote deploys; skip this step and report it.")
        branch = ref[5:] if ref.startswith("HEAD:") else str(ref)
        if branch.startswith("refs/heads/"):
            branch = branch[len("refs/heads/"):]
        if not re.match(r"\w[\w./-]*$", branch) or ".." in branch or branch.lower() == "head" or re.match(r"(refs|heads|tags)/", branch):
            raise bad
        defaults, seen = {"main", "master"}, set()
        for c in where:
            root = git_root(c) if c and os.path.isdir(c) else None
            if root is None or root in seen:
                continue
            seen.add(root)
            if branch.lower() not in defaults:
                if (root, remote) not in self.branches:
                    self.branches[root, remote] = self.default_branch(c, remote)
                defaults.add(self.branches[root, remote])
            if not ref.startswith("HEAD:") and self.git_out([c], ["rev-parse", "--verify", "--quiet", "refs/tags/" + branch]):
                raise Deny("that name is a tag; auto mode pushes branches only. " + PUSH_FORM)
        if branch.lower() in defaults:
            raise Deny("auto mode never pushes to the default branch; push a feature branch and open a pull request.")

    def gh(self, args):
        plain, k = [], 0
        while k < len(args):
            if args[k] in ("-R", "--repo", "--hostname"):
                k += 1
            elif not args[k].startswith("-"):
                plain.append(str(args[k]))
            k += 1
        a, b = (plain + ["", ""])[:2]
        if a:
            known(a if not a.startswith("@") else "", "the gh command")
        if a == "pr" and (HOLE in b or b == "merge"):
            raise Deny("auto mode never merges; leave the pull request for the user.")
        if a == "api":
            method = None
            for i, x in enumerate(args):
                if x in ("-X", "--method"):
                    method = "".join(args[i + 1:i + 2]).upper()
                elif x.startswith(("-X", "--method=")):
                    method = x[2:].lstrip("=").upper() if x.startswith("-X") else x[9:].upper()
            fields = any(re.match(r"-[fF]|--field|--raw-field|--input", x) for x in args)
            if "graphql" in plain[1:]:
                writes = any(HOLE in x or "mutation" in x.lower() or "=@" in x or x.startswith("--input") for x in args)
            else:
                writes = method != "GET" if method is not None else fields
            if writes:
                raise Deny("gh api is read-only in auto mode; use gh pr create, edit or comment. Merging is left to the user.")
        elif b in GH_DENIED.get(a, ()) or (a in GH_DENIED and HOLE in b) or a in ("secret", "variable", "ssh-key", "gpg-key") \
                or (a == "auth" and any(x in ("-t", "--show-token") for x in args)):
            raise Deny(f"auto mode does not run gh {a} {b}; report the step instead.")

    # ---- production and infrastructure

    def infra(self, name, rest, shown):
        def stop(what):
            raise Deny(f"auto mode does not touch production or shared infrastructure ({what}); skip this step and report it.")

        plain, k = [], 0
        while k < len(rest):
            if rest[k] in INFRA_VALUE_OPTS and name in INFRA:
                k += 1
            elif not rest[k].startswith("-"):
                plain.append(str(rest[k]))
            k += 1
        info = len(rest) == 1 and rest[0] in ("--version", "-version", "--help", "-help", "-v", "-h")
        if name in INFRA:
            if not info and not (plain and (plain[0] in INFRA[name] or " ".join(plain[:2]) in INFRA[name])):
                stop(name)
            if name in ("kubectl", "oc") and any(re.search(r"(^|[,/])secrets?\b", x.lower()) for x in plain[1:]):
                raise Deny("that reads private data; work without it.")
        elif name in CLOUD:
            if any(re.match(r"secrets?(manager)?$|ssm$|keyvault$|print-access-token$", x) for x in plain):
                raise Deny("that reads private data; work without it.")
            if not info and (not any(x.split("-")[0] in CLOUD_READ for x in plain[:4])
                             or any(y in CLOUD_WRITE for x in plain for y in re.split(r"[-:]", x.lower()))):
                stop(name)
        elif name in DB_CLIENTS and any(re.search(r"\b(drop\s+(database|schema|table)|truncate|dropdatabase)\b", x, re.I) for x in rest):
            raise Deny("auto mode does not drop or empty databases.")
        elif name not in TEXT_COMMANDS:
            if any(pair in PUBLISH for pair in zip([name] + plain, plain)):
                stop(f"{name} {plain[0]}")
            if name in ("docker", "podman") and "--push" in rest:
                stop(f"{name} push")
            for x in [str(shown)] + plain[:2] if self.base(str(shown)) not in MULTI else []:
                x = re.split(r"[\\/]", x.lower())[-1]
                if x in LOCAL_WORDS:
                    return
                if OPS_RE.match(x) or RELEASE_RE.match(x):
                    break
            if name in INTERPRETERS and rest[:1] == ["-m"] and rest[1:2] and rest[1] in ("alembic", "twine"):
                self.infra(str(rest[1]), rest[2:], rest[1])
            if name in INTERPRETERS and (rest[:1] == ["-m"] and rest[1:2] and rest[1] in ("pytest", "unittest", "compileall", "json.tool")
                                         or rest and re.match(r"wf_(build|parallel|mem|auto|plan)\.py$", re.split(r"[\\/]", rest[0])[-1])):
                return
            prev = ""
            for i, a in enumerate([str(shown)] + [str(x) for x in rest]):
                t = a.lower()
                # A path counts only when it is what runs: the command itself, or a shell's or interpreter's script.
                if re.search(r"[\\/]", t):
                    runs = i == 0 or (i == 1 and name in SHELLS | PWSH | INTERPRETERS) or (i == 2 and name == "go" and rest[0] == "run")
                    t = re.split(r"[\\/]", t)[-1] if runs else ""
                # `python -m x` names what runs; elsewhere the word after -m, --title and so on is text.
                text = prev in MESSAGE_OPTS and not (name in INTERPRETERS and i == 2 and prev == "-m")
                if not text and not re.search(r"(^|[:._-])(test|tests|lint)([:._-]|$)", t) and OPS_RE.match(t):
                    stop("a migrate, deploy or publish step")
                if not text and RELEASE_RE.match(t) and (name in RELEASERS or i == 0 or (i == 1 and name in SHELLS | INTERPRETERS)):
                    stop("a release step")
                prev = a

    # ---- deletes

    def deletes(self, name, rest):
        low = [a.lower() for a in rest]
        end = rest.index("--") if "--" in rest else len(rest)
        if name in PS_DELETE and (self.ps or name in ("remove-item", "ri")):
            named = [a for a in rest if not a.startswith("-")]
            if not named and self.feeds is not None:  # Get-ChildItem <folder> | Remove-Item
                if self.base(self.feeds[0]) not in ("get-childitem", "gci", "dir", "ls", "get-item", "gi"):
                    self.delete_targets([])
                takes = ("-filter", "-include", "-exclude", "-depth", "-erroraction", "-ea")
                src = self.feeds[1:]
                picks = [a for i, a in enumerate(src) if i and src[i - 1].lower() in ("-filter", "-include")]
                self.find_scope([a for i, a in enumerate(src) if not a.startswith("-") and not (i and src[i - 1].lower() in takes)], picks)
                return
            if any(re.match(r"-r(e[a-z]*)?(:|$)|-(rf|fr)$|/s$", a) for a in low):
                takes = ("-filter", "-include", "-exclude", "-erroraction", "-ea", "-errorvariable", "-ev")
                self.delete_targets([a for i, a in enumerate(rest) if not a.startswith("-") and not (i and low[i - 1] in takes)])
        elif name == "rm":
            if any(short(a, "rR") or opt(a, "--recursive") or a.startswith(HOLE) for a in rest[:end]):
                self.delete_targets([a for a in rest[:end] if not a.startswith("-")] + rest[end + 1:])
        elif name in ("rd", "rmdir", "del", "erase"):
            if any(re.match(r"(//?[a-z])*//?s(/|$)", a) for a in low):
                self.delete_targets([a for a in rest if not re.match(r"(//?[a-z])+$", a, re.I)])
        elif name in ("rimraf", "del-cli", "shred"):
            self.delete_targets([a for a in rest if not a.startswith("-")])
        elif name == "robocopy":
            if any(a in ("/mir", "/purge", "//mir", "//purge") for a in low):
                self.delete_targets([a for a in rest if not re.match(r"//?[a-z]+(:|$)", a, re.I)][1:2])
        elif name == "rsync" and any(a.startswith(("--del", "--remove-source")) for a in rest):
            self.delete_targets([a for a in rest if not a.startswith("-")][-1:])

    # ---- writes by commands

    def writes(self, name, rest):
        """Files a command creates, changes or removes must be in the worktrees or the temp folder."""
        if self.ps and name in PS_WRITES:
            targets = self.ps_targets(PS_WRITES[name], rest)
        elif name in OUTPUT_OPTS:
            targets = [x for i, a in enumerate(rest) for o in OUTPUT_OPTS[name]
                       for x in (rest[i + 1:i + 2] if a == o or (o == "-outfile" and a.lower() == o)
                                 else [a[len(o):].lstrip("=")] if a.startswith(o) and (o[:2] != "--" or a[len(o)] == "=") else [])]
            if name == "curl":  # -fsSLo file, and PowerShell's curl -OutFile
                targets += [x for i, a in enumerate(rest) if re.match(r"-[a-zA-Z]+o$", a) or a.lower() == "-outfile" for x in rest[i + 1:i + 2]]
        elif name == "dd":
            targets = [a[3:] for a in rest if a.startswith("of=")]
        elif name == "sed":
            if not any(re.match(r"-[nEersuz]*i|--in-place", a) for a in rest):
                return
            scripted = any(a in ("-e", "-f") or a.startswith(("--expression=", "--file=")) for a in rest)
            plain = [a for i, a in enumerate(rest) if a and not a.startswith("-") and not (i and rest[i - 1] in ("-e", "-f"))]
            targets = plain if scripted else plain[1:]
        elif name in WRITES:
            kind, takes = WRITES[name]
            plain, into, k = [], [], 0
            end = rest.index("--") if "--" in rest else len(rest)
            while k < len(rest):
                a = rest[k]
                if k < end and kind in ("last", "both") and (a == "-t" or a.startswith("--target-directory")):
                    into.append(a.split("=", 1)[1] if "=" in a else "".join(rest[k + 1:k + 2]))
                    k += 0 if "=" in a else 1
                elif k < end and a in takes:
                    k += 1
                elif k > end or not (a.startswith("-") or re.match(r"//?[a-z]$", a, re.I)):
                    plain.append(a)
                k += 1
            # cp, ln: the last word is written. mv: the sources go away too.
            targets = into + (plain if kind in ("all", "both") else [] if into else plain[1:][-1:])
        else:
            return
        for t in targets:
            self.write_target(t)

    def ps_targets(self, kind, rest):
        named, plain, k = {}, [], 0
        while k < len(rest):
            a = rest[k].lower()
            if a.startswith("-") and len(a) > 1 and a[1].isalpha():
                key, colon, val = rest[k].partition(":")
                key = key.lower()
                if not colon and not re.match(r"-(force|fo|recurse|r|re|rec|append|nonewline|passthru|confirm|whatif|noclobber|container|asbytestream|verbose|vb|debug|db)$", key):
                    k += 1
                    val = "".join(rest[k:k + 1])
                if re.match(r"-(p(a|at|ath)?|l(it[a-z]*)?|pspath|file[a-z]*)$", key):
                    named["path"] = named.get("path", []) + [val]
                elif re.match(r"-(d|de|des[a-z]*|newname)$", key):
                    named["dest"] = [val]
            else:
                plain.append(rest[k])
            k += 1
        if kind == "all":
            return named.get("path", []) + plain
        if kind == "path":
            return named.get("path") or plain[:1]
        src = named.get("path") or plain[:1]
        dest = named.get("dest") or (plain[-1:] if len(plain) > (0 if "path" in named else 1) else [])
        return dest + (src if kind == "both" else [])

    def write_target(self, t):
        t = str(t)
        if not t or t == "-" or HOLE in t or t.lower() in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "$null"):
            return
        if self.ps and re.match(r"[A-Za-z]{2,}:", t):
            if re.match(r"(env|variable|function|alias|temp):", t, re.I):
                return
            raise Deny("auto mode does not change registry keys or other machine settings.")
        if re.search(r"[*?\[]", t):
            t = re.split(r"[*?\[]", t)[0]
            t = t[:max(t.rfind("/"), t.rfind("\\" if os.name == "nt" else "/")) + 1] or "."
        # One file at a time, so the current folder is enough; recursive deletes check every candidate.
        saved, self.cwds = self.cwds, [self.here] if self.here else self.cwds
        try:
            if None in self.cwds and not os.path.isabs(t) and not t.startswith(("/", "~")):
                return
            for p in self.paths(t):
                check_write(p, self.roots)
        finally:
            self.cwds = saved

    def delete_targets(self, targets):
        if not targets:
            raise Deny("name the folder to delete; a recursive delete of an unknown target is not run in auto mode.")
        for t in targets:
            text = str(t).replace("\\", "/") if os.name == "nt" else str(t)
            parts = text.split("/")
            wild = next((i for i, p in enumerate(parts) if re.search(r"[*?\[]", p)), None)
            if wild is not None:
                if ".." in parts[wild:]:
                    raise Deny("write the delete path out.")
                text = "/".join(parts[:wild]) or ("/" if text.startswith("/") else ".")
            if re.match(r"[A-Za-z]{2,}:", text):
                raise Deny("auto mode does not delete registry keys or other machine settings.")
            if not text or HOLE in text or re.search(r"[%$]", text):
                raise Deny("the delete target is only known when the command runs; write its path out.")
            for p in self.paths(text):
                q = os.path.normpath(p)
                # A link is deleted, not followed, so only its folder is resolved.
                q = os.path.realpath(q) if wild is not None else os.path.join(os.path.realpath(os.path.dirname(q)), os.path.basename(q))
                if not any(inside(q, r) for r in self.roots + temp_roots()) or any(below(r, q) for r in self.roots):
                    raise Deny("recursive deletes are limited to paths inside the worktree or a folder in the temp folder.")
                for r in self.roots:
                    if any(os.path.isdir(t) and below(t, q) for t in worktrees(r)):
                        raise Deny("that would delete a git worktree and any work in it; use git worktree remove <path>.")
                    rel = os.path.relpath(os.path.normcase(q), norm(r)).replace("\\", "/") if inside(q, r) else ""
                    if rel.split("/")[0] == ".git" or rel in (".claude", ".claude/worktrees", ".claude/hooks"):
                        raise Deny("that would delete the repository's git data, worktrees or Claude settings.")

    def find(self, rest):
        starts, skip = [], 0
        while skip < len(rest) and re.match(r"-[HLP]$|-[DO]", rest[skip]):
            skip += 2 if rest[skip] == "-D" else 1
        for a in rest[skip:]:
            if a.startswith(("-", "(", "!")):
                break
            starts.append(a)
        scoped = "-delete" in rest
        for k, a in enumerate(rest):
            if a in ("-exec", "-execdir", "-ok", "-okdir"):
                body = []
                for x in rest[k + 1:]:
                    if x in (";", "+"):
                        break
                    body.append(mk(x.replace("{}", HOLE)))
                if body and self.base(body[0]) == "rm":
                    scoped = True
                elif body:
                    self.argv(body)
        if scoped:
            names = ("-name", "-iname", "-path", "-ipath", "-regex", "-iregex")
            self.find_scope(starts, [a for i, a in enumerate(rest) if i and rest[i - 1] in names and rest[max(0, i - 2)] not in ("!", "-not")])

    def find_scope(self, starts, picks):
        """Deletes found below `starts`. From the worktree's root, that needs a name pattern that does not match everything."""
        for s in starts or [mk(".")]:
            folder, tail = os.path.split(s)
            names = list(picks)
            if re.search(r"[*?\[]", tail) and not re.search(r"[*?\[]", folder):  # Get-ChildItem *.pyc
                s, names = folder or ".", names + [tail]
            if not self.covers_root(s):
                self.delete_targets([mk(s)])
            elif not names or not all(x.strip("*.?/\\") for x in names) or not all(any(below(p, r) for r in self.roots) for p in self.paths(s)):
                raise Deny("that would delete the whole worktree or more; say which folder and names to delete.")


# Telemetry counts denials by the rule that raised them.
KINDS = {"push": "push", "default_branch": "push", "git": "git", "gh": "github", "infra": "production", "stop": "production",
         "delete_targets": "delete", "find_scope": "delete", "deletes": "delete", "check_write": "write", "write_target": "write",
         "config_args": "write", "private_word": "private", "screen": "private", "known": "unclear", "paths": "unclear"}


def evaluate(event):
    """None when the tool call may go ahead, else the reason it is denied. Never raises."""
    return judge(event)[0]


def judge(event):
    """(reason or None, kind of denial)."""
    try:
        return screen(event), None
    except Deny as e:
        return f"wf-build auto mode: {e}", KINDS.get(traceback.extract_tb(e.__traceback__)[-1].name, "other")
    except ParseError as e:
        return f"wf-build auto mode: this command could not be read safely ({e}). Split it into simpler commands.", "unclear"
    except Exception as e:  # fail closed
        return f"wf-build auto mode: the guard failed ({type(e).__name__}), so the call is denied. Try a simpler command.", "error"


def screen(event):
    """None, or Deny."""
    tool, inp, cwd = event["tool_name"], event.get("tool_input") or {}, event.get("cwd") or os.getcwd()
    if not isinstance(tool, str) or not isinstance(inp, dict):
        raise ValueError("unexpected event")
    if tool in SHELL_TOOLS:
        if tool == "Monitor" and "command" not in inp:
            return None
        Guard(cwd, ps=tool == "PowerShell").source(inp["command"])
    elif tool in FILE_READ | FILE_WRITE:
        roots = work_roots(cwd)
        for key in ("file_path", "path", "notebook_path", {"Glob": "pattern", "Grep": "glob"}.get(tool)):
            val = inp.get(key)
            if not val:
                continue
            if private(val, roots):
                raise Deny("that names a private file (environment, key, credential or secret file). Work without it.")
            if tool in FILE_WRITE:
                check_write(os.path.join(cwd, os.path.expanduser(val)), roots)
    return None


def count(event, kind):
    """Count a denial. Runs after the answer is printed, and can never change it."""
    try:
        sys.dont_write_bytecode = True
        cwd = os.environ.get("CLAUDE_PROJECT_DIR") or (event.get("cwd") if isinstance(event, dict) else None)
        if cwd and os.path.isdir(cwd):
            os.chdir(cwd)  # the state folder belongs to the project
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "wf-build", "scripts"))
        import wf_auto
        wf_auto.record("denials", kind)
    except (Exception, SystemExit):
        pass


def pre_output(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def permission_output(event, reason):
    tool = event.get("tool_name") if isinstance(event, dict) else None
    if reason is None and tool not in ANSWERED:
        reason = f"wf-build auto mode: {tool} is not available unattended. Take your recommendation, or skip the step and report it."
    decision = {"behavior": "allow"} if reason is None else {"behavior": "deny", "message": reason}
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}


DEADLINE = 20  # seconds; below the hook's timeout in auto-settings.json, so a slow check denies instead of being killed


def main(phase):
    lock, answered, event = threading.Lock(), [], {}

    def answer(out):
        """Print the hook's one answer (None: no objection). True if this call was the one that answered."""
        if not lock.acquire(timeout=2):
            raise OSError("the answer could not be written")
        try:
            if answered:
                return False
            answered.append(True)
            if out is not None:
                print(json.dumps(out), flush=True)
            return True
        finally:
            lock.release()

    def give_up():
        code = 1  # with onFailure block, a hook that cannot answer denies
        try:
            reason = "wf-build auto mode: checking this took too long, so the call is denied. Run one command at a time; before a push, " \
                     "run git remote set-head <remote> -a."
            late = answer(permission_output({}, reason) if phase == "permission" else pre_output(reason))
            code = 0
            if late:
                counter = threading.Thread(target=count, args=(event, "timeout"), daemon=True)
                counter.start()
                counter.join(3)
        finally:
            os._exit(code)  # a helper process of git may still hold a pipe that the main thread waits on

    timer = threading.Timer(DEADLINE, give_up)
    timer.daemon = True
    timer.start()
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except ValueError:
        event = {}
    reason, kind = judge(event)
    if phase == "permission":
        # A call the guard denies is counted before the prompt, so only an unanswered tool is counted here.
        out = permission_output(event, reason)
        kind = "tool" if reason is None and out["hookSpecificOutput"]["decision"]["behavior"] == "deny" else None
        answer(out)
    else:
        answer(pre_output(reason) if reason else None)
    if kind:
        count(event, kind)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "pre"))
