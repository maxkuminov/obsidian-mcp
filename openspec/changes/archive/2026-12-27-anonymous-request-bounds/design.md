## Decisions

**D1. The body is counted inside `receive()`, not before the app.** Reading first is simpler, but then every answer waits for the body, the rate limiter's 429 included. Past the limit the middleware sends the 413 itself and tells the app the client disconnected. Every route already has to survive a disconnect, so a route that lets the failure propagate and one that catches it (`/token`, `/register`, `verify_csrf`) both end without a new code path. What the app still sends is dropped, so there is one response start. A `ClientDisconnect` that comes out of the app after that is swallowed; any other exception still propagates, because it is a bug.

**D2. If the app has already begun its answer, no 413 is sent.** The app is told the client left and may finish its answer.

**D3. A field that is not text is dropped where the form is read.** Handlers then see it as missing and need no check of their own. A NUL stays: such a value hashes, and the client lookup already refuses it.

**D4. The login lookup still runs, with no name.** `username` is NOT NULL, so it matches nothing, and the path costs one round trip like any unknown user's. The page and the record show U+FFFD in place of each character the database cannot hold.

**D5. The multipart charset is refused once, beside the body limit.** Every anonymous form route had its own way to raise on a decoded surrogate, and two codecs raise inside the parser. The check calls the parser and the codec lookup Starlette uses, on the same header, rather than matching text. The surrogate filters of D3 and D4 stay as a second line.

## Accepted limitations

- L1 A route that reads its body holds what it already took (a rate-limit slot, a session) while a slow body arrives, as before the patch.
- L2 The 413 leaves no security record of its own. When the size was counted rather than declared, the route may record what it records for a body that failed to parse.
