"""Shared GitHub credentials for analysis scripts using `gh` or read-only REST.

The token lives outside the repo in ~/.config/github/credentials.json:

    {"token": "ghp_..."}        # "github_token" / "GITHUB_TOKEN" keys also accepted

A classic PAT with no scopes, or a fine-grained PAT with read access to
NVIDIA/TensorRT-LLM, is enough (the repo is read-only for this skill).
If GH_TOKEN / GITHUB_TOKEN is already set in the environment it wins; if
neither it nor the file provides a token, `gh` falls back to its own login.
"""

import json
import os
from pathlib import Path

GITHUB_CREDS_PATH = Path.home() / ".config" / "github" / "credentials.json"
_PLACEHOLDER_PREFIX = "<"


def load_token(path: Path = GITHUB_CREDS_PATH):
    """Return the token from env or the credentials file, else None."""
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    for key in ("token", "github_token", "GITHUB_TOKEN"):
        tok = (data.get(key) or "").strip() if isinstance(data, dict) else ""
        if tok and not tok.startswith(_PLACEHOLDER_PREFIX):
            return tok
    return None


def gh_env():
    """Environment for `subprocess.run(["gh", ...], env=gh_env())`."""
    env = dict(os.environ)
    tok = load_token()
    if tok:
        env["GH_TOKEN"] = tok
    return env


def read_github_json(path, timeout=30):
    """GET one API-relative GitHub JSON response with the shared credentials."""
    import io
    import re
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit
    from urllib.request import Request, urlopen
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        raise ValueError('GitHub path must be API-relative')
    token = load_token()

    def get(request_path, credential):
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'trtllm-ci-analysis'}
        if credential:
            headers['Authorization'] = 'Bearer ' + credential
        request = Request('https://api.github.com/' + request_path.lstrip('/'), headers=headers, method='GET')
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as error:
            body = error.read()
            # Preserve both an actionable message and a readable response body.
            response_body = body.decode('utf-8', errors='replace')
            reason = f'{error.reason}; GET /{request_path.lstrip("/")}; {response_body}'
            detailed = HTTPError(error.url, error.code, reason, error.headers, io.BytesIO(body))
            detailed.response_body = response_body
            detailed.api_path = request_path
            raise detailed from error

    try:
        return get(path, token)
    except HTTPError as error:
        # Some credentials can read public repository contents but cannot search
        # that repository. Retry only this specific visibility rejection, only
        # after confirming that the sole scoped repository is public.
        query = parse_qs(parsed.query).get('q', [''])[0]
        repos = re.findall(r'(?<!\S)repo:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?=\s|$)', query)
        visibility_error = 'The listed users and repositories cannot be searched'
        if not (token and parsed.path.lstrip('/') == 'search/issues' and error.code == 422
                and visibility_error in error.response_body and len(repos) == 1):
            raise
        try:
            repository = get('repos/' + repos[0], token)
        except HTTPError:
            raise error
        if repository.get('private') is not False:
            raise
        return get(path, None)
