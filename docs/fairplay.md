# FairPlay preview API

For players on Apple devices. A channel's preview can describe a FairPlay HLS
stream: the manifest, the license URL, the certificate and how to write the
license request. It is opt-in: without the `fairplay` parameter the preview
answers as it always has.

## Asking

`GET /api/channels/<id>/preview?fairplay=<mode>`

| Mode | What the player gets |
| --- | --- |
| `1` or `proxy` | FastChannels' own URLs. The manifest, certificate and license go through FastChannels and the service's credentials stay on the server. |
| `direct` | The service's own manifest, license URL, headers and certificate, for a player that does the key exchange itself. |

`direct` falls back to the proxied URLs when the source cannot describe its
request as a template (Peacock signs the request), or when a first exchange has
to go through the proxy (DirecTV Stream, until it has activated).

`direct` hands the player whatever the license needs, which for some sources is
an account token or cookie. Use it only for a player you trust with those.

A channel with no FairPlay stream answers as if `fairplay` had not been given.

## The answer

`preview_url` is the HLS manifest. Under `channel`:

| Field | Meaning |
| --- | --- |
| `license_type` | `fairplay` |
| `license_url` | Where to POST the license request. |
| `license_headers` | Headers to send with it. |
| `server_certificate_url` | Where to GET the application certificate, with `server_certificate_headers` if given. |
| `server_certificate` | The certificate itself in base64, instead of a URL. |
| `req_data` | Base64 of the request body template. Absent: send the raw SPC. |
| `content_id` | Template for the content identifier given to the key request. Absent: the key URI's id. |
| `unwrapper`, `unwrapper_params` | How to get the CKC out of the answer (`direct` only; the proxy answers the raw CKC). |
| `expires_at` | Unix time after which to ask for a new preview (`direct` only). |

The player fills in the templates itself, in the proxied form too: the license
proxy passes the body on as it comes.

| Placeholder | Replaced with |
| --- | --- |
| `{CHA-B64}` | The SPC in base64. |
| `{CHA-B64U}` | The SPC in base64, URL-encoded. |
| `{SKD}` | The playlist's whole `skd://` key URI. |
| `{SKD-HOST}` | Its host. |
| `{SKD-ID}` | What follows `skd://`. |
| `{SKD-PARAM:x}` | Its query parameter `x`. |
| `{CONTENT-ID}` | The filled-in `content_id`. |

`unwrapper` is a comma-separated list applied in order: `json` takes the value
at `unwrapper_params.path_data` (`a/b/0`), `base64` decodes it.

## Proxy routes

- `GET /play/<source>/<channel id>/fairplay.m3u8` redirects to the manifest.
- `GET /play/<source>/fairplay/certificate?channel_id=<id>` answers the certificate bytes.
- `POST /play/<source>/fairplay/license?channel_id=<id>` takes the request body and answers the raw CKC, or 502 when the service refused.
