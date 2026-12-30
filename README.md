# parking-proxy

A tiny public web page for reading and changing one Home Assistant `input_select`, such as where the car is parked, from a phone without a VPN, while Home Assistant itself stays off the internet.

It holds **no Home Assistant token**. Home Assistant pushes the current value to it, and the page can only ask a local-only webhook to pick one of the existing options. One Python file, standard library only.

```
phone ──HTTPS──► tunnel / reverse proxy ──► parking-proxy :8099  (page, under /<ACCESS_KEY>/)
                                              │            ▲
                    POST /api/webhook/<id>    │            │  POST :8098/push  (X-Push-Key)
                                              ▼            │
                                          Home Assistant (LAN)
```

## Image

```
ghcr.io/rskolden/parking-proxy:latest
```

Built for `linux/amd64` and `linux/arm64` and published only when something in it has changed: the program or the Dockerfile (on a push to `main`), or the Python base image (checked every Saturday). Version tags (`v1.2.3`) also publish `:1.2.3` and `:1.2`.

## Settings

All settings are environment variables. Nothing is built into the image.

| Variable | Needed | Default | What |
|---|---|---|---|
| `HA_URL` | yes | | Home Assistant on the LAN, e.g. `http://192.168.1.10:8123` |
| `HA_WEBHOOK_ID` | yes | | Id of the local-only webhook that sets the option (see below) |
| `ACCESS_KEY` | yes | | At least 24 characters. The page lives at `/<ACCESS_KEY>/`, everything else answers 404. Treat the URL as a password. |
| `PUSH_KEY` | yes | | At least 24 characters. Home Assistant sends it in the `X-Push-Key` header. |
| `LANGUAGE` | | `en` | `en` or `sv` |
| `TZ` | | `UTC` | Time zone for "changed at", e.g. `Europe/Stockholm` |
| `PAGE_TITLE` | | "Parking" / "Parkering" | Heading and tab title |
| `PUBLIC_BIND` | | `0.0.0.0:8099` | The page. Expose it only to your tunnel or reverse proxy. |
| `PUSH_BIND` | | `0.0.0.0:8098` | Pushes from Home Assistant. Keep it on the LAN. |
| `STATE_FILE` | | `/data/state.json` | Last value, options, previous value and when it changed |

Make keys with `openssl rand -hex 24`.

## Running it

```yaml
services:
  parking-proxy:
    image: ghcr.io/rskolden/parking-proxy:latest
    restart: unless-stopped
    env_file: parking-proxy.env          # the settings above
    ports:
      - "192.168.1.20:8098:8098"         # LAN address of this host, for Home Assistant's pushes
    volumes:
      - ./data:/data                     # writable by uid 10001, or set `user:` to the folder's owner
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
```

Point a tunnel (for example Cloudflare Tunnel) or a reverse proxy at port 8099. Don't publish 8099 on the host itself.

## Home Assistant

The examples use `input_select.parking_location`; use your own entity.

`secrets.yaml`:

```yaml
parking_proxy_push_key: <PUSH_KEY>
```

`configuration.yaml` (then restart Home Assistant):

```yaml
rest_command:
  parking_proxy_push:
    url: "http://<proxy host>:8098/push"
    method: POST
    content_type: "application/json"
    headers:
      X-Push-Key: !secret parking_proxy_push_key
    payload: >-
      {{ {"state": states('input_select.parking_location'),
          "options": state_attr('input_select.parking_location', 'options') or []} | to_json }}
```

Two automations. In the first, put your `HA_WEBHOOK_ID` in place of `<HA_WEBHOOK_ID>`:

```yaml
alias: "Parking: set from proxy"
triggers:
  - trigger: webhook
    webhook_id: <HA_WEBHOOK_ID>
    allowed_methods: [POST]
    local_only: true
conditions:
  - condition: template
    value_template: >-
      {{ trigger.json is defined and trigger.json.option is defined
         and trigger.json.option in state_attr('input_select.parking_location', 'options') }}
actions:
  - action: input_select.select_option
    target:
      entity_id: input_select.parking_location
    data:
      option: "{{ trigger.json.option }}"
mode: queued
```

```yaml
alias: "Parking: push to proxy"
triggers:
  - trigger: state
    entity_id: input_select.parking_location
  - trigger: homeassistant
    event: start
  - trigger: time_pattern
    minutes: /15
actions:
  - action: rest_command.parking_proxy_push
mode: queued
```

Run the second one once so the page gets the current value. Then open `https://<your hostname>/<ACCESS_KEY>/` on the phone and add it to the home screen.

## API

| Port | Request | Answer |
|---|---|---|
| 8099 | `GET /<key>/` | the page |
| 8099 | `GET /<key>/state` | `{"state", "options", "previous", "changed"}` (`changed` in unix seconds) |
| 8099 | `POST /<key>/set` with `option` (form field or JSON) | 303 to the page, or JSON `{"ok": ...}` |
| 8098 | `POST /push` with header `X-Push-Key` and `{"state": "...", "options": [...]}` | 204 |

## Security

- No Home Assistant token. The worst a stranger with the full URL can do is pick one of the existing options.
- Wrong paths answer 404, and the key is never logged (only address, method and status).
- Requests over 8 KB are refused. Options are HTML-escaped. The page sends `no-store`, `no-referrer`, `noindex`, `DENY` framing and a Content-Security-Policy that blocks all scripts.
- The image runs as uid 10001 and works with a read-only file system and no capabilities.

## Development

```bash
python -m unittest -v
```

## License

MIT, see [LICENSE](LICENSE).
