## ADDED Requirements

### Requirement: Request bodies outside `/mcp` and `/transfer` SHALL be bounded
The server SHALL answer HTTP 413 to a request whose body exceeds 64 KiB on `/register`, `/token` and `/revoke`, or 1 MiB on any other path outside `/mcp` and `/transfer/`, which keep their own limits. A declared `Content-Length` over the limit SHALL be refused without reading the body. Any other body SHALL be read only when the application asks for it, and SHALL be counted as it arrives. An undeclared body over the limit SHALL therefore be refused with 413 when the application reads it; a route that answers without reading SHALL NOT be affected by its size. A refusal SHALL produce exactly one response and no unhandled exception, whether the route propagates or catches the failed read. If the application has already begun its response, no 413 SHALL be sent.

#### Scenario: A declared length over the limit
- **WHEN** a request to `/token` declares a `Content-Length` of 65,537
- **THEN** it SHALL be answered 413 and none of its body SHALL be read

#### Scenario: An undeclared body passes the limit
- **WHEN** a route such as `/token`, `/revoke`, `/register`, `/authorize`, `/admin/auth/login` or `/admin/auth/logout` reads a chunked body that passes its limit
- **THEN** the caller SHALL receive exactly one response, a 413, no further body SHALL be read, and no exception SHALL reach the server log

#### Scenario: A body at the limit
- **WHEN** a body of exactly the route's limit is sent
- **THEN** the route SHALL receive it whole

#### Scenario: An answer that needs no body does not wait for one
- **WHEN** a request is refused by the `/token` rate limiter or matches no route
- **THEN** the 429 or 404 SHALL be sent without reading the body

### Requirement: A multipart form SHALL be accepted only in UTF-8
Outside `/mcp` and `/transfer/`, the server SHALL answer HTTP 400, before any route runs and without reading the body, to a `multipart/form-data` request whose `Content-Type` carries a `charset` parameter that does not name UTF-8. An absent parameter and any alias or letter case of UTF-8 SHALL be accepted. The header SHALL be parsed by the parser the form reader itself uses, so a repeated, quoted or extended parameter cannot be read differently by the two. A urlencoded form SHALL be unaffected, because its reader ignores the parameter.

#### Scenario: A codec that yields lone surrogates or raises
- **WHEN** an anonymous multipart request to `/admin/auth/login`, `/admin/auth/logout`, `/authorize`, `/token` or `/revoke` names `utf-7`, `punycode` or `undefined` as its charset
- **THEN** it SHALL be answered 400 and no exception SHALL reach the server log

#### Scenario: A repeated parameter
- **WHEN** the header carries `charset=utf-8; charset=utf-7`
- **THEN** the request SHALL be refused, because the form reader uses the last one

### Requirement: A login name the database cannot hold SHALL be treated as an unknown user
`POST /admin/auth/login` SHALL answer a username that contains a NUL or a lone surrogate exactly as it answers an unknown username: the same status and page, and one `panel_login_failed` record with reason `unknown_user`. That value MUST NOT be sent to the database. The page and the record SHALL show U+FFFD in place of each such character.

#### Scenario: A NUL in the username
- **WHEN** a login is submitted with the username `max` followed by a NUL
- **THEN** the response SHALL be the 401 page of an unknown username, no statement SHALL carry the NUL, and the record SHALL carry reason `unknown_user` and no NUL
