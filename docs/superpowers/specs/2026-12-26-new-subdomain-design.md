# Add a new subdomain

Status: approved 2026-12-26; revised the same day so the user names the container and chooses public or private. Public services go through SWAG. Private services use a Tailscale Service.

## Intent

Give SWAG Control a subdomain and a Docker container, say whether it is public or private, and have it work out how to publish the service: the address, the port, and the SWAG settings. Everything runs on one Unraid server under one domain. Today a new service means writing the proxy file by hand on the server, because the app only edits files that already exist.

**Success:** those three answers give a correct draft, normally with nothing else to fill in, that goes live through the existing review, `nginx -t` and reload steps. For a private service, they give the exact Tailscale command and steps to follow.

## Goals

- Check that the container exists, then find its address, port and protocol from Docker and show why each was chosen.
- Give exact instructions for making a private service reachable only over Tailscale.
- Use SWAG's own sample for the app when there is a usable one.
- Never overwrite a file, and leave no new file behind when validation fails.

## Non-goals

- Creating DNS records or certificates. The existing certificate and catch-all DNS record cover `*.example.com`.
- Subfolder proxies; deleting or renaming proxy files.
- Adding login protection. The app warns about it for public services instead.
- Running Tailscale commands or changing the tailnet. The app would need control of Tailscale on the server and an account key.
- Changing containers or their networks.

**Anti-goal:** a confident wrong guess. When the evidence is ambiguous, the app asks.

## What the user sees

1. **New proxy** above the file list opens a form with three fields: the subdomain, the container (type a name or pick from the list), and access, **Private** or **Public**. Private is preselected. The resulting address is shown and changes with the access choice.
2. The app checks the container and shows the route, the reason and the sample it chose. If there are several possible ports it asks for one here. The protocol can be changed, and so can the port when there is more than one. For a public service that cannot be reached, the address and port can be typed.

For a **public** service:

3. **Continue to editor** opens the generated text as an unsaved new file. Save, diff, activation and results work as they do for edits. The diff shows every line as added.
4. The activation dialog for a new file warns that anyone on the internet may be able to reach the service, so it needs its own login.

For a **private** service, no proxy file or draft is created. The app shows numbered steps with copyable text:

1. In Tailscale's admin console, define a Service named `<subdomain>` on `tcp:443`.
2. On the server, run `tailscale serve --service=svc:<subdomain> --https=443 <target>`.
3. Approve the server under the Service's **Service hosts**.
4. Open `https://<subdomain>.<tailnet>`. The first visit can take a minute while the certificate is issued. If the service rejects the name, add it to that service's allowed hosts.

It also says that the server must be a tagged device, that step 2 needs Tailscale installed on the server itself, and that the name must not already be a Service on this server. It shows the command that undoes step 2.

The form says that Private adds an address and does not change existing access. If SWAG already serves `<subdomain>.<domain>`, the result names the file and says that access stays as it is.

## Rules

**Subdomain.** One DNS label; input is lowercased, and a pasted full address has the domain removed. The rest of this rule applies to public services. The file is `<subdomain>.subdomain.conf`, the form SWAG loads. Refuse it if that file exists, or if another loadable file already serves the hostname through its `server_name`, naming that file. For example, `wiki` is already served by `wikijs.subdomain.conf`. Quoted names count. A loadable file that cannot be read is named in a note, because it could not be checked. This check covers the proxy folder only. At activation nginx reports the same name listed twice anywhere, but not a wildcard or regex name that also matches.

**Container.** Required, and must exist in Docker; otherwise the app says so and suggests names that are close. The name is compared ignoring case, and Docker's own spelling is written to the file. Stopped containers are allowed and marked. SWAG itself is refused. If Docker cannot be reached, the app says it could not check, rather than that the container is missing.

**Access.** Docker cannot show whether a service should be public, so the user always chooses.

- **Public** uses SWAG and adds no access restriction.
- **Private** uses a Tailscale Service, reachable only from the tailnet and subject to its access rules. The app never publishes a private service through SWAG.

**Address for a public service.**

| Situation | Address | Port |
|---|---|---|
| Shares a user-defined network with SWAG | Container name | Container's internal port |
| Otherwise, with a published port | Server address setting | Published port |
| Host networking | Server address setting | Container's own port |
| None of these | Explain that SWAG cannot reach it; the user can type a route | |

Docker's default `bridge` network does not count as shared, because container names do not resolve there. A port published only on `127.0.0.1` does not count as published, because SWAG cannot reach it.

**Target for a private service.** `tailscale serve` runs on the server, so the container needs a published port or host networking: `http://127.0.0.1:<port>`, or the specific IP if the port is published on one. An `https` container uses `https+insecure://`, because its certificate will not match. Without a published port, the app says to publish one in the container's template.

**Port.** Ports are chosen by the container's own port number, then mapped to the published one where needed. Use the sample's port if the container has it. Otherwise use the only TCP port. If several remain, the user chooses.

**Protocol.** Use the sample's protocol, otherwise `http`.

**Sample.** Used for public services, and for the port and protocol of private ones. Match `<name>.subdomain.conf.sample` on the container name, then on the last part of the image name (`linuxserver/radarr` gives `radarr`). Only `server_name`, `$upstream_app`, `$upstream_port` and `$upstream_proto` are replaced; everything else is kept. A sample is usable when it has one server name of the form `name.*` and one value for each upstream setting. In the installed set, 251 of 262 subdomain samples qualify. For the rest, use the standard layout and say so.

**Standard layout.** The shape most existing files use: the SSL include, `client_max_body_size 0`, and one `location /` with the proxy and resolver includes and the upstream settings. `server_name` is the full hostname.

## Activation of a new file

The existing checks still apply: auto reload must be `false` and the folder must be writable. The differences are:

- The file must still not exist. If it does, report a conflict and change nothing. Creation is exclusive, so a file added at the same moment is not overwritten.
- There is no original to back up.
- If `nginx -t` fails, remove the new file and report `validation_failed`. The draft is kept.
- If `nginx -t` passes but warns that one of the new file's own server names conflicts, remove the new file, do not reload, and report `validation_failed`, naming the host. nginx only warns about a duplicate name. Conflicts about other names are ignored.
- If the reload fails, or Docker stops answering, remove the new file and report `active_state_uncertain`. Once a reload was attempted, also say that SWAG may still be serving the file until it is reloaded or restarted.

## Settings

- `SWAG_UI_DOMAIN`, for example `example.com`. Without it, **Public** is unavailable and the form says which setting to add.
- `SWAG_UI_TAILNET`, for example `tail1234.ts.net`. Without it, the private steps show `<your tailnet>` in the address.
- `SWAG_UI_SERVER_ADDRESS`, for example `192.168.1.10`. Without it, only containers that share a network with SWAG can be routed automatically.

All three are optional, so existing deployments still start. They are settings because the repository is shared code.

## Safety

- Listing containers is a new read-only use of the Docker socket. The list returns each container's name, state and image to signed-in users; checking a container also returns its ports and the chosen route. The app never returns environment variables.
- Docker commands stay fixed; user input never becomes part of one.
- Samples are read-only and are read with the same size, symlink and encoding checks as proxy files. They are not listed or editable.
- Values placed in the generated file are validated: hostname or IP, port 1 to 65535, `http` or `https`.

## Approaches considered

1. **Docker plus SWAG samples (chosen).** Docker supplies the route, and samples supply app-specific settings. The cost is reading sample files, which the app ignored until now.
2. **Docker only.** Simpler, but apps such as Plex would need their extra settings added by hand.
3. **AI gateway writes the file.** Flexible, but unpredictable, dependent on the gateway, and sends container details to it.

For private access:

1. **Tailscale Service (chosen).** Works when SWAG is down and needs no DNS record. The user runs one command and does two steps in the admin console, and needs Tailscale on even at home.
2. **SWAG with an allow list.** The app could do nearly all of it, but each private name needs its own DNS record.
3. **A login in front of SWAG** (Authelia, Authentik). Means running another service. It can be added later.

## Calls made in this design

- Build it in the current Python app. `docs/superpowers/plans/2026-12-08-rust-backend.md` treats the Python behaviour as its specification and says the frontend does not change, so update that plan to include this feature.
- Keep the draft database schema unchanged, so existing data and the Rust plan are unaffected.
- The AI assistant becomes available for a new file once it has been activated.

## Left to the builder

API shape, module layout, how a draft is marked as new, and visual details that follow the existing UI.

## Checks

Automated tests cover each row of the address table, ambiguous ports, missing containers, the private command for each kind of container, sample and fallback generation, hostname conflicts, and every activation outcome, including a file that appears before activation. The generated file is also run through `nginx -t` in a disposable SWAG container. README setup, scope and troubleshooting text are updated.
