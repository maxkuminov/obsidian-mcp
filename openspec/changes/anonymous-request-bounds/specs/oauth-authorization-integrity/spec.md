## MODIFIED Requirements

### Requirement: A scope change applies to every live token in the grant family
A scope change made from the control panel SHALL be written to every non-revoked token sharing the target's `grant_id` in one transaction, and MUST NOT be reverted by a subsequent rotation. Revoked tokens MUST keep the scope they carried when they were revoked. The token id the request names identifies the grant only: whether there is anything to change SHALL be decided from the family's live tokens, read under the family's lock, and a grant with none left SHALL be reported to the operator as not changed.

#### Scenario: Downgrading the access row also downgrades the refresh row
- **WHEN** an operator changes a grant's scope to `read` using its access token row
- **THEN** the paired refresh token's scope SHALL also become `read`

#### Scenario: A downgrade survives the next refresh
- **WHEN** the client refreshes after the grant was downgraded to `read`
- **THEN** the newly minted tokens SHALL NOT carry `readwrite`
- **AND** the token response's `scope` SHALL NOT contain `readwrite`

#### Scenario: Revoked rows keep their historical scope
- **WHEN** a grant containing a revoked token has its scope changed
- **THEN** the revoked token's scope SHALL be left unchanged

#### Scenario: The page was drawn before the client refreshed
- **WHEN** an operator submits a change to `read` with the id of a token that a refresh has since rotated away
- **THEN** every live token of the grant SHALL carry the new scope

#### Scenario: Nothing is left to change
- **WHEN** a scope change names a grant whose tokens are all revoked
- **THEN** no scope SHALL be written and the page SHALL say that the access is already revoked

## ADDED Requirements

### Requirement: An OAuth form field that is not text SHALL count as missing
`/token` and `/revoke` SHALL treat any form field that arrives as a file part, or whose value contains a lone surrogate, as a field that was not sent. `POST /authorize` SHALL do the same for `resource` and SHALL answer 422 when one of its declared fields arrives as a file part. No such field SHALL cause a 5xx response or an unhandled exception.

#### Scenario: A credential sent as a file
- **WHEN** `code`, `code_verifier` or `refresh_token` reaches `/token` as a file part
- **THEN** the response SHALL be the `invalid_request` 400 of a missing parameter

#### Scenario: A revocation token sent as a file
- **WHEN** `token` reaches `/revoke` as a file part
- **THEN** the response SHALL be the constant 200 of a missing token

### Requirement: The OAuth panel SHALL bound the never-approved clients it lists
`/admin/oauth` SHALL list every client in the viewer's scope that was ever approved, and at most the 20 newest that never were, that is, clients with no recorded use and no token. When it leaves some out it SHALL say so. The number of database statements the page runs MUST NOT grow with the number of never-approved registrations.

#### Scenario: A flood of registrations
- **WHEN** thousands of clients have registered and none was approved
- **THEN** the page SHALL list the 20 newest of them and every approved client, SHALL state that older registrations are not listed, and SHALL run no more statements than with 100 such clients
