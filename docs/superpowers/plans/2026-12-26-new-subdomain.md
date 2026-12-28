# New Subdomain Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** From a subdomain, a container name and Public or Private, produce a ready-to-review SWAG proxy file (public) or exact Tailscale Service steps (private).

**Architecture:** `publish.py` reads Docker and decides the route. `proxyconf.py` is pure text: it renders the standard layout or fills in a SWAG sample, and finds hostname conflicts. New files reuse the draft and activation flow, marked by an empty `base_hash`. The React form lives in its own component and hands the generated text to the existing editor.

**Tech Stack:** Python 3.12, FastAPI, docker-py, pytest; React 19, TypeScript. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-26-new-subdomain-design.md`

## Global Constraints

- Branch `feat/new-subdomain`, from `origin/main`. Commits stay local; pushing needs the pre-PR review gate.
- New settings are optional: `SWAG_UI_DOMAIN`, `SWAG_UI_SERVER_ADDRESS`, `SWAG_UI_TAILNET`. No real domain, IP or tailnet name in code, tests or README; use `example.com`, `192.168.1.10`, `tail1234.ts.net`.
- User input never shapes a Docker command. File paths for existing files come from directory listings.
- API responses never include container environment variables.
- The SQLite schema does not change. `base_hash == ""` (`NEW_FILE`) marks a new file.
- Every Docker call keeps the 30-second `DOCKER_TIMEOUT`; Docker failures include `OSError`.
- `make lint`, `make coverage` (80%) and `make security` pass after every task.

## Review Focus

1. **Docker unreachable while the form is open.** Say it could not check, never "container not found". `test_docker_failure_is_503_not_missing` (Task 4).
2. **User pastes `Wiki.example.com` instead of `wiki`.** Accept it as `wiki`. `test_subdomain_is_normalised` (Task 1).
3. **Container uses another container's network** (`NetworkMode: container:<id>`, common for VPN setups). Report it as unreachable, do not guess. `test_borrowed_network_is_unreachable` (Task 2).
4. **Port published only on `127.0.0.1`.** Public: unreachable. Private: works. `test_loopback_port_is_private_only` (Task 2).
5. **Someone creates the file between draft and activation.** Conflict, and their file is untouched. `test_new_file_conflict_keeps_existing` (Task 3).

---

### Task 1: Settings and proxy text

**Files:** Create `backend/app/proxyconf.py`, `backend/tests/test_proxyconf.py`. Modify `backend/app/settings.py`, `backend/app/files.py`, `backend/tests/test_api.py` (`make_settings`).

**Interfaces — Produces:**
- `Settings.domain`, `.server_address`, `.tailnet`: `str | None = None`, declared last. `validate()` rejects values that are not a hostname (domain, tailnet) or a hostname/IP (server address), naming the variable.
- `files.read_text(directory: Path, name: str, pattern: re.Pattern) -> str`: the checks now in `read_proxy` (listing lookup, `O_NOFOLLOW`, regular file, 1 MiB, UTF-8). `read_proxy` uses the same helper and behaves as before. `files.SAMPLE_PATTERN` matches `<name>.subdomain.conf.sample`.
- `proxyconf.Route(protocol: str, address: str, port: int)`, frozen; construction raises `ValueError` for anything but `http`/`https`, a hostname/container name/IP, or port 1–65535.
- `proxyconf.normalise_subdomain(value: str, domain: str | None) -> str`, raises `ValueError`.
- `proxyconf.Sample(text: str, protocol: str, port: int)`; `parse_sample(text: str) -> Sample | None` (`None` when not usable under the spec's Sample rule).
- `proxyconf.render(host: str, route: Route, sample: Sample | None) -> str`
- `proxyconf.serving_file(proxy_dir: Path, subdomain: str, domain: str) -> str | None`

- [ ] **Step 1: Write failing tests**
  - `test_subdomain_is_normalised`: `" Wiki.example.com "` → `"wiki"`; `"a.b"`, `"-x"`, `""`, `"x_y"`, `"a;b"` and a 64-character label raise.
  - `test_render_standard_layout`: contains `server_name wiki.example.com;`, `set $upstream_app wikijs3;`, `set $upstream_port 3000;`, `set $upstream_proto http;`, the `ssl.conf`, `proxy.conf` and `resolver.conf` includes, and `client_max_body_size 0;`.
  - `test_render_sample_replaces_only_route_lines`: a two-location sample with a custom header; both locations get the new route, the header, comments and commented-out `server_name` lines are byte-identical.
  - `test_unusable_samples`: two ports, two server names, `server_name <container_name>.*`, and no upstream each give `None`.
  - `test_serving_file`: finds `wiki.*` and `wiki.example.com` in `wikijs.subdomain.conf`; ignores commented lines, `wiki2.*`, and files SWAG does not load (`x.subdomain copy.conf`); an unreadable file is skipped.
  - `test_route_rejects_injection`: address `"a; include /x"`, port `0`, port `65536`, protocol `"ftp"` raise.
  - `test_optional_publish_settings`: unset gives `None`; `SWAG_UI_DOMAIN="exa mple"` fails `validate()` naming the variable.
- [ ] **Step 2:** `uv run --frozen --extra dev python -m pytest backend/tests/test_proxyconf.py -q` fails on import.
- [ ] **Step 3: Implement.** Replacement is line-based with anchored regexes, so commented lines never match.
- [ ] **Step 4:** Full test suite passes, including the unchanged `test_files.py`.
- [ ] **Step 5: Commit** `feat: render proxy files from a layout or a SWAG sample`

### Task 2: Decide the route from Docker

**Files:** Create `backend/app/publish.py`, `backend/tests/test_publish.py`.

**Interfaces**
- Consumes: Task 1; `swag.docker_client`.
- Produces:
  - `list_containers(client, swag_name: str) -> list[dict]`: `{"name", "state", "image"}`, sorted, SWAG excluded, from one `client.api.containers(all=True)` call.
  - `class ContainerNotFound(LookupError)` with `.suggestions: list[str]` (at most 5, `difflib.get_close_matches` plus substring matches); `class PublishError(ValueError)`.
  - `plan(request: PublishRequest, *, settings: Settings, client) -> dict`, where `PublishRequest(subdomain, container, access, port=None, protocol=None, address=None)`. `port` is the container's own port, except with `address`, when both are used as typed.
  - Result keys: `status` (`"ready"`, `"choose_port"`, `"unreachable"`), `access`, `subdomain`, `url`, `container` (`{"name", "state"}`), `ports` (`list[int]`), `route` (`{"protocol", "address", "port"}` or `None`), `reason`, `sample` (`str | None`), `note` (`str | None`). Public and ready adds `name`, `content`; private and ready adds `command`, `undo`.

- [ ] **Step 1: Write failing tests** with a fake client whose attrs use Docker's shape (`Config.ExposedPorts`, `HostConfig.PortBindings`, `HostConfig.NetworkMode`, `NetworkSettings.Networks`).
  - `test_shared_network_uses_name_and_internal_port`: route `http wikijs3 3000`, name `wiki.subdomain.conf`.
  - `test_default_bridge_uses_server_address_and_published_port`: `4000` published as `4001` → `192.168.1.10:4001`.
  - `test_host_network_uses_own_port`; `test_missing_server_address_is_explained` (`unreachable`, reason names `SWAG_UI_SERVER_ADDRESS`).
  - `test_borrowed_network_is_unreachable`; `test_loopback_port_is_private_only`.
  - `test_multiple_ports_ask`: `choose_port`, `ports == [80, 8080]`, no `content`; passing `port=8080` gives `ready`. UDP ports are ignored.
  - `test_sample_supplies_port_and_protocol`: matched by container name, then by image `lscr.io/linuxserver/radarr:latest`; `sample` holds the file name.
  - `test_unusable_sample_falls_back_with_note`.
  - `test_private_command`: exactly `tailscale serve --service=svc:wiki --https=443 http://127.0.0.1:3000`; `undo` is `tailscale serve clear svc:wiki`; `url` is `https://wiki.tail1234.ts.net`; no `name` or `content`. An `https` container gives `https+insecure://127.0.0.1:…`; a port bound to `192.168.1.10` uses that IP.
  - `test_private_without_published_port_is_unreachable`, even on a network shared with SWAG.
  - `test_container_name_ignores_case`: `grafana` → `Grafana`. `test_missing_container_suggests`. `test_swag_itself_is_refused`.
  - `test_taken_subdomain`: an existing `wiki.subdomain.conf`, and `wikijs.subdomain.conf` serving `wiki`, raise `PublishError` naming the file; both are allowed for private.
  - `test_public_needs_domain`: `PublishError` naming `SWAG_UI_DOMAIN`.
  - `test_manual_address_is_used_as_typed`.
- [ ] **Step 2:** Tests fail on import. **Step 3: Implement.** **Step 4:** Tests pass.
- [ ] **Step 5: Commit** `feat: work out a service's route from Docker`

### Task 3: Draft and activate a new file

**Files:** Modify `backend/app/files.py`, `backend/app/drafts.py`, `backend/app/swag.py`; tests in `test_swag.py`, `test_api.py`.

**Interfaces — Produces:** `files.NEW_FILE = ""`. `DraftStore.create` and `swag.activate` keep their signatures and accept `base_hash=NEW_FILE`. A new file's name must end in `.subdomain.conf`.

- [ ] **Step 1: Write failing tests**
  - `test_new_draft_diff_is_all_additions`; `test_new_draft_for_existing_file_conflicts` (409); `test_new_draft_needs_subdomain_name` (409 for `x.conf`).
  - `test_new_file_is_created`: content matches, mode `0644`, `reload_requested`, no backup written.
  - `test_new_file_conflict_keeps_existing`: `conflict`, existing bytes unchanged, no `nginx` command run.
  - `test_new_file_removed_when_validation_fails` (`validation_failed`, no reload); `test_new_file_removed_when_reload_fails` and `test_new_file_removed_when_docker_drops` (`active_state_uncertain`).
  - `test_new_file_blocked_by_auto_reload`, and by an unwritable folder: nothing created.
  - `test_failed_new_file_kept_if_changed_by_someone_else`: content replaced during `nginx -t` is left in place and the message says so.
- [ ] **Step 2:** Tests fail. **Step 3: Implement.** Create with `O_CREAT | O_EXCL | O_NOFOLLOW` at the final path; `FileExistsError` is a conflict and must not trigger removal. Remove only while the content is still the candidate's.
- [ ] **Step 4:** Full suite passes; existing activation tests are unchanged.
- [ ] **Step 5: Commit** `feat: draft and activate new proxy files`

### Task 4: API

**Files:** Modify `backend/app/main.py`, `backend/tests/test_api.py`.

**Interfaces — Produces:**
- `GET /api/containers` (auth) → `{"containers": [...], "domain", "tailnet"}`.
- `POST /api/publish/plan` (auth and CSRF; changes nothing) → `plan()`'s dict. Errors use `{"detail": str}`: 404 missing container, with suggestions in the text; 409 `PublishError`; 422 invalid input; 503 Docker failure, `"Could not check Docker. Is the socket available?"`.

- [ ] **Step 1: Write failing tests:** `test_docker_failure_is_503_not_missing`; both routes 401 signed out; plan 403 without CSRF; each status above; `test_public_flow_end_to_end` (plan → draft → apply → file listed by overview); `test_no_environment_in_responses` (a fake container with `SECRET=hunter2`).
- [ ] **Step 2:** Tests fail. **Step 3: Implement** with Docker work in `asyncio.to_thread`. **Step 4:** Tests pass.
- [ ] **Step 5: Commit** `feat: add container and publish-plan endpoints`

### Task 5: New proxy form

**Files:** Create `frontend/src/api.ts` (move `api` and `message` out of `App.tsx`), `frontend/src/NewProxy.tsx`. Modify `frontend/src/App.tsx`, `frontend/src/styles.css`.

**Interfaces — Produces:** `NewProxy({ csrf, onContinue, onClose }: { csrf?: string; onContinue: (name: string, content: string) => void; onClose: () => void })`.

- [ ] **Step 1: Build the form** in the existing modal style. Subdomain; container input with a `datalist`, stopped containers marked; Private/Public radios, Private preselected; the resulting address. **Check** calls the plan endpoint. The result shows route, reason, sample and note. `choose_port` shows a port select; `unreachable` shows the reason and, for public, address and port inputs. Editing any field clears the result.
- [ ] **Step 2: Public:** **Continue to editor** opens `{ name, content: '', sha256: '' }` as the file with the generated text as unsaved content. It uses the existing discard prompt if there are unsaved edits. While `sha256 === ''`, the header says `New file` and the AI section is hidden. The list highlight and AI call use `file.name`, because `selected` is null. The activation dialog adds: `Anyone on the internet may be able to reach this service. Make sure it has its own login.`
- [ ] **Step 3: Private:** show the spec's numbered steps, with Copy buttons for the command, the undo command and the address, and the tagged-device note.
- [ ] **Step 4:** Lint, typecheck and `npm run build` pass.
- [ ] **Step 5: Commit** `feat: add the New proxy form`

### Task 6: Documentation and end-to-end check

**Files:** Modify `README.md`, `.env.example`, `compose.yaml`, `docs/superpowers/plans/2026-12-08-rust-backend.md`.

- [ ] **Step 1: README and config:** the feature, three settings in the Compose and template instructions, reading samples and listing containers in the scope and security text, new-file recovery, and troubleshooting rows for unreachable containers, a rejected host name, and "service hosts must be tagged nodes".
- [ ] **Step 2: Rust plan:** change the reference commit to this branch's result, add `proxyconf` and `publish` tasks, the two routes, the settings and `NEW_FILE`; correct "the frontend does not change".
- [ ] **Step 3: Disposable SWAG:** start `lscr.io/linuxserver/swag` with a throwaway `/config` and `SWAG_AUTORELOAD=false`. Run `nginx -t` on the standard layout and on filled-in samples (radarr, plex, nextcloud). Then activate one good and one deliberately broken new file through the app. Remove only the containers and folders this step created.
- [ ] **Step 4: Browser:** public flow, private flow, port choice, missing container, taken subdomain, desktop and phone width.
- [ ] **Step 5:** `make check coverage dependency-check` passes. **Commit** `docs: describe publishing a new subdomain`
