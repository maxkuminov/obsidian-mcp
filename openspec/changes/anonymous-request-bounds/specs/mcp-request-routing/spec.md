## ADDED Requirements

### Requirement: A WebSocket upgrade on the MCP mount SHALL be refused without an exception
MCP is served over HTTP only. The server SHALL close a WebSocket connection to `/mcp/` with code 1008 before accepting it, and SHALL NOT look up a credential or raise an unhandled exception for it.

#### Scenario: An anonymous upgrade
- **WHEN** a client without a credential opens a WebSocket to `/mcp/`
- **THEN** the only message sent SHALL be the close, and no traceback SHALL be logged
