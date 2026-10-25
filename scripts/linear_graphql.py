"""Every Linear API string used by scripts/review_to_linear.py, kept here for review.

Field names checked against:
- https://linear.app/developers/graphql (endpoint, auth headers, mentions)
- https://linear.app/developers/oauth-2-0-authentication (scopes, client credentials)
- https://linear.app/developers/oauth-actor-authorization (actor=app)
- https://raw.githubusercontent.com/linear/linear/master/packages/sdk/src/schema.graphql

Stdlib only, no imports: review_to_linear.py loads this file by path because the
workflow runs `python -I`, which keeps the script directory off sys.path.
"""

LINEAR_URL = "https://api.linear.app/graphql"
# Client credentials grant (form POST, client id and secret by HTTP Basic); the reply's
# access_token acts as the app (actor=app) and is fetched fresh at the start of each run.
LINEAR_TOKEN_URL = "https://api.linear.app/oauth/token"  # noqa: S105 (a URL, not a secret)
BOT_SCOPE = "read,write"

# Only the review-low label is read, so it is asked for by name: an issue with more labels
# than one page can never hide it.
Q_ISSUE = """query Issue($id: String!, $label: String!) {
  issue(id: $id) {
    id
    identifier
    url
    labels(filter: { name: { eq: $label } }, first: 10) { nodes { id name } }
    comments(first: 100) { nodes { body } pageInfo { hasNextPage endCursor } }
  }
}"""
Q_COMMENTS = """query IssueComments($id: String!, $after: String) {
  issue(id: $id) {
    comments(first: 100, after: $after) { nodes { body } pageInfo { hasNextPage endCursor } }
  }
}"""
M_COMMENT = """mutation Comment($issueId: String!, $body: String!) {
  commentCreate(input: { issueId: $issueId, body: $body }) { success }
}"""
Q_LABEL = """query Label($name: String!) {
  issueLabels(filter: { name: { eq: $name } }, first: 10) { nodes { id name team { id } } }
}"""
M_LABEL_CREATE = """mutation LabelCreate($name: String!, $color: String!) {
  issueLabelCreate(input: { name: $name, color: $color }) { success issueLabel { id } }
}"""
M_ADD_LABEL = """mutation AddLabel($id: String!, $labelId: String!) {
  issueAddLabel(id: $id, labelId: $labelId) { success }
}"""
M_REMOVE_LABEL = """mutation RemoveLabel($id: String!, $labelId: String!) {
  issueRemoveLabel(id: $id, labelId: $labelId) { success }
}"""

# The operator to @mention. `viewer` would be the bot itself with the bot token, so the
# user is looked up by id (preferred) or email. A user's `url` (its profile URL) written
# in comment markdown renders as a mention of that user.
Q_USER_BY_ID = """query AlertUser($id: String!) {
  user(id: $id) { id displayName url }
}"""
Q_USER_BY_EMAIL = """query AlertUserByEmail($email: String!) {
  users(filter: { email: { eq: $email } }, first: 1) { nodes { id displayName url } }
}"""
