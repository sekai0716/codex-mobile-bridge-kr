"""Check consistency of native login records. The official runtime authenticates tokens."""
import json

from bridge.features.accounts.subscription import claims


class WorkspaceMismatch(ValueError):
    def __init__(self):
        super().__init__('无法确认所选工作区的登录信息，请重新登录该工作区')


def access_matches(token, owner):
    if not isinstance(token, str) or not isinstance(owner, list) or len(owner) != 3:
        return False
    payload = claims(token)
    route = payload.get('https://api.openai.com/auth')
    return (isinstance(route, dict) and isinstance(owner[0], str) and bool(owner[0].strip())
            and isinstance(owner[1], str) and bool(owner[1].strip())
            and route.get('chatgpt_account_id') == owner[0] and payload.get('sub') == owner[1])


def token_owner(auth):
    if not isinstance(auth, dict) or auth.get('auth_mode') not in (None, 'chatgpt'):
        return None
    tokens = auth.get('tokens')
    if not isinstance(tokens, dict) or not isinstance(tokens.get('id_token'), str):
        return None
    # The ID token identifies the user. Workspace routing follows the access token.
    login = claims(tokens['id_token'])
    owner = [tokens.get('account_id'), login.get('sub'), login.get('email')]
    if (isinstance(owner[2], str) and owner[2].strip()
            and access_matches(tokens.get('access_token'), owner)):
        return owner
    return None


def matches_row(owner, row):
    return bool(isinstance(owner, list) and len(owner) == 3 and row.get('kind') == 'chatgpt'
                and owner == row.get('tokenOwner')
                and row.get('accountId', owner[0]) == owner[0] and row.get('email', owner[2]) == owner[2])


def checked_credentials(path, row):
    """Return only the exact bytes checked, even if a refresh replaces the file."""
    try:
        content = path.read_bytes()
        owner = token_owner(json.loads(content))
    except (OSError, ValueError):
        raise WorkspaceMismatch() from None
    if not matches_row(owner, row):
        raise WorkspaceMismatch()
    return content


def check_runtime_credentials(path, row, response):
    checked_credentials(path, row)
    check_runtime_owner(response, row['tokenOwner'])


def check_runtime_owner(response, owner):
    if not isinstance(response, dict):
        raise WorkspaceMismatch()
    account = response.get('account') or {}
    route = response.get('workspaceRouting') or {}
    if (not owner or not isinstance(account, dict) or not isinstance(route, dict)
            or account.get('type') != 'chatgpt' or account.get('email') != owner[2]
            or route.get('chatgptAccountId', owner[0]) != owner[0]):
        raise WorkspaceMismatch()
