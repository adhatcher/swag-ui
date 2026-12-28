import { type FormEvent, useEffect, useRef, useState } from 'react'
import { ArrowRight, Copy, X } from 'lucide-react'
import { api, message } from './api'

type Access = 'private' | 'public'
type Container = { name: string; state: string; image: string }
type Listing = { containers: Container[]; domain: string | null; tailnet: string | null }
type Plan = {
  status: 'ready' | 'choose_port' | 'unreachable'
  access: Access
  subdomain: string
  url: string
  container: { name: string; state: string }
  /** The container's own port numbers, which can differ from the published one in `route`. */
  ports: number[]
  route: { protocol: string; address: string; port: number } | null
  reason: string
  sample: string | null
  note: string | null
  /** Public and ready only. */
  name?: string
  content?: string
  /** Private and ready only. */
  command?: string
  undo?: string
}
/** Everything a check depends on. Empty choices are left for the server to decide. */
type Inputs = {
  subdomain: string
  container: string
  access: Access
  port: string
  protocol: string
  address: string
}

const NO_CHOICES = { port: '', protocol: '', address: '' }
const UNKNOWN_TAILNET = '<your tailnet>'
const LABEL = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/
const STOPPED = ['created', 'exited', 'dead']
const HEADINGS = {
  ready: 'Ready',
  choose_port: 'Choose a port',
  unreachable: 'Cannot be reached yet',
}

/** The address to expect before a check. The server's own answer replaces it. */
function expectedUrl({ subdomain, access }: Inputs, { domain, tailnet }: Listing) {
  let label = subdomain.trim().toLowerCase()
  for (const suffix of access === 'private' ? [tailnet, domain] : [domain]) {
    const ending = `.${suffix?.toLowerCase()}`
    if (suffix && label.endsWith(ending)) label = label.slice(0, -ending.length)
  }
  const host = access === 'private' ? tailnet ?? UNKNOWN_TAILNET : domain
  return host && LABEL.test(label) ? `https://${label}.${host}` : null
}

function routeText({ protocol, address, port }: NonNullable<Plan['route']>) {
  return `${protocol}://${address.includes(':') ? `[${address}]` : address}:${port}`
}

function CopyText({ name, text }: { name: string; text: string }) {
  const code = useRef<HTMLElement>(null)
  const [outcome, setOutcome] = useState('')

  async function copy() {
    setOutcome('')
    try {
      // Browsers leave out navigator.clipboard on plain HTTP, so this can throw.
      await navigator.clipboard.writeText(text)
      setOutcome('Copied')
    } catch {
      if (code.current) window.getSelection()?.selectAllChildren(code.current)
      setOutcome('Text selected. Press Ctrl+C or ⌘C to copy it.')
    }
  }

  return (
    <div className="copy-text">
      <code ref={code}>{text}</code>
      <button type="button" className="outline-button" aria-label={`Copy ${name}`} onClick={copy}>
        <Copy size={15} />Copy
      </button>
      <span className="copy-outcome" role="status">{outcome}</span>
    </div>
  )
}

function PrivateSteps({ service, url, command, undo }: {
  service: string
  url: string
  command: string
  undo: string
}) {
  return (
    <section className="private-steps" aria-labelledby="private-steps-title">
      <h3 id="private-steps-title">Finish in Tailscale</h3>
      <p>The server must be a tagged device in Tailscale.</p>
      <ol>
        <li>
          In Tailscale’s admin console, define a Service named <code>{service}</code> on <code>tcp:443</code>.
        </li>
        <li>
          On the server, run:
          <CopyText name="command" text={command} />
          <p>
            This needs Tailscale installed on the server itself. Use a name that is not already a
            Service on this server.
          </p>
        </li>
        <li>Approve the server under the Service’s <strong>Service hosts</strong>.</li>
        <li>
          Open:
          <CopyText name="address" text={url} />
          {url.includes(UNKNOWN_TAILNET) && (
            <p>Replace {UNKNOWN_TAILNET} with your tailnet’s name. Set SWAG_UI_TAILNET to fill it in here.</p>
          )}
          <p>
            The first visit can take a minute while the certificate is issued. If the service rejects
            the name, add it to that service’s allowed hosts.
          </p>
        </li>
      </ol>
      <p>To undo step 2, run:</p>
      <CopyText name="undo command" text={undo} />
    </section>
  )
}

export function NewProxy({ csrf, onContinue, onClose }: {
  csrf?: string
  onContinue: (name: string, content: string) => void
  onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const firstField = useRef<HTMLInputElement>(null)
  const latestCheck = useRef(0)
  const [listing, setListing] = useState<Listing | null>(null)
  const [listingError, setListingError] = useState('')
  const [inputs, setInputs] = useState<Inputs>({ subdomain: '', container: '', access: 'private', ...NO_CHOICES })
  const [checked, setChecked] = useState<{ inputs: Inputs; plan: Plan } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    // A modal dialog keeps focus inside itself and closes on Escape.
    if (!dialog.current?.open) dialog.current?.showModal()
    firstField.current?.focus()
  }, [])

  useEffect(() => {
    let cancelled = false
    api<Listing>('/api/containers')
      .then(result => { if (!cancelled) setListing(result) })
      .catch(err => { if (!cancelled) setListingError(message(err)) })
    return () => { cancelled = true }
  }, [])

  // The last plan keeps the port, protocol and address fields in place during a new check.
  // Its result is shown only while the inputs are the very ones it was made from.
  const lastPlan = checked?.plan
  const plan = checked?.inputs === inputs ? checked.plan : null

  function edit(changes: Partial<Inputs>) {
    latestCheck.current += 1 // Ignore the answer to any check still running.
    setBusy(false)
    setError('')
    setInputs({ ...inputs, ...changes })
  }

  function editService(changes: Partial<Inputs>) {
    edit({ ...NO_CHOICES, ...changes })
    setChecked(null)
  }

  async function check(changes: Partial<Inputs> = {}) {
    const request = { ...inputs, ...changes } // A new object, so the last result is out of date.
    const id = ++latestCheck.current
    setInputs(request)
    setBusy(true)
    setError('')
    try {
      const result = await api<Plan>('/api/publish/plan', 'POST', {
        subdomain: request.subdomain,
        container: request.container,
        access: request.access,
        port: request.port ? Number(request.port) : null,
        protocol: request.protocol || null,
        address: request.address.trim() || null,
      }, csrf)
      if (id === latestCheck.current) setChecked({ inputs: request, plan: result })
    } catch (err) {
      if (id === latestCheck.current) setError(message(err))
    } finally {
      if (id === latestCheck.current) setBusy(false)
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!busy) void check()
  }

  const noDomain = listing !== null && !listing.domain
  const url = lastPlan?.url ?? (listing && expectedUrl(inputs, listing))
  const wanted = inputs.container.trim().toLowerCase()
  const containerState = lastPlan?.container.state
    ?? listing?.containers.find(item => item.name.toLowerCase() === wanted)?.state

  const showAddress = inputs.access === 'public' && lastPlan !== undefined
    && (lastPlan.status === 'unreachable' || checked?.inputs.address !== '')
  const showPort = lastPlan !== undefined
    && (showAddress || lastPlan.status === 'choose_port' || lastPlan.ports.length > 1 || inputs.port !== '')
  const listPorts = !showAddress && lastPlan !== undefined && lastPlan.ports.length > 0
  const showProtocol = lastPlan?.status === 'ready' || inputs.protocol !== ''

  return (
    <dialog ref={dialog} className="modal new-proxy" aria-labelledby="new-proxy-title" onClose={onClose}>
      <button type="button" className="modal-close" aria-label="Close" onClick={onClose}><X size={19} /></button>
      <div className="eyebrow">NEW PROXY</div>
      <h2 id="new-proxy-title">Add a subdomain</h2>
      <form onSubmit={submit}>
        <div className="field">
          <label htmlFor="new-subdomain">Subdomain</label>
          <input
            id="new-subdomain"
            ref={firstField}
            required
            maxLength={253}
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            placeholder="wiki"
            value={inputs.subdomain}
            onChange={e => editService({ subdomain: e.target.value })}
          />
        </div>

        <div className="field">
          <label htmlFor="new-container">Container</label>
          <input
            id="new-container"
            required
            maxLength={255}
            list="new-container-names"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            placeholder="Type a name or pick one"
            aria-describedby="new-container-hint"
            value={inputs.container}
            onChange={e => editService({ container: e.target.value })}
          />
          <datalist id="new-container-names">
            {listing?.containers.map(({ name, state }) => (
              <option key={name} value={name} label={STOPPED.includes(state) ? `${name} (stopped)` : undefined} />
            ))}
          </datalist>
          <div id="new-container-hint" className="field-hint" role="status">
            {listingError && <p>{listingError} You can still type a container name.</p>}
            {containerState && STOPPED.includes(containerState) && <p>This container is stopped.</p>}
          </div>
        </div>

        <fieldset className="field">
          <legend>Access</legend>
          <label className="access-choice">
            <input
              type="radio"
              name="new-access"
              checked={inputs.access === 'private'}
              onChange={() => editService({ access: 'private' })}
            />
            <span><strong>Private</strong>Adds an address that only your Tailscale network can open. Existing access does not change.</span>
          </label>
          <label className="access-choice">
            <input
              type="radio"
              name="new-access"
              checked={inputs.access === 'public'}
              disabled={noDomain}
              aria-describedby={noDomain ? 'new-access-hint' : undefined}
              onChange={() => editService({ access: 'public' })}
            />
            <span><strong>Public</strong>Anyone on the internet may be able to open it.</span>
          </label>
          {noDomain && <p id="new-access-hint" className="field-hint">To use Public, set SWAG_UI_DOMAIN.</p>}
        </fieldset>

        <div className="new-address">
          <span>Address</span>
          <strong>{url || (listing ? 'Enter a subdomain to see it.' : 'Shown after the check.')}</strong>
        </div>

        <div className="plan-status" role="status">
          {busy && <p>Checking…</p>}
          {plan && (
            <>
              <h3>{HEADINGS[plan.status]}</h3>
              <p>{plan.reason}</p>
              {plan.note && <p>{plan.note}</p>}
            </>
          )}
        </div>
        {error && <div className="form-error" role="alert">{error}</div>}

        {plan?.route && (
          <dl className="plan-route">
            <div><dt>Route</dt><dd>{routeText(plan.route)}</dd></div>
            {(plan.sample || plan.access === 'public') && (
              <div><dt>Sample</dt><dd>{plan.sample ?? 'None. Uses the standard layout.'}</dd></div>
            )}
          </dl>
        )}

        {(showAddress || showPort || showProtocol) && (
          <div className="plan-choices">
            {showAddress && (
              <div className="field wide">
                <label htmlFor="new-address">Address SWAG should use</label>
                <input
                  id="new-address"
                  maxLength={253}
                  autoComplete="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  placeholder="192.168.1.10"
                  value={inputs.address}
                  onChange={e => edit({ address: e.target.value })}
                />
              </div>
            )}
            {showPort && (
              <div className="field">
                <label htmlFor="new-port">{showAddress ? 'Port' : 'Container port'}</label>
                {listPorts ? (
                  <select
                    id="new-port"
                    value={lastPlan.ports.includes(Number(inputs.port)) ? inputs.port : ''}
                    onChange={e => void check({ port: e.target.value })}
                  >
                    {/* A published port can differ from the container's, so do not guess which was picked. */}
                    <option value="" disabled>
                      {lastPlan.status === 'ready' ? 'Chosen for you' : 'Choose a port'}
                    </option>
                    {lastPlan.ports.map(port => <option key={port} value={port}>{port}</option>)}
                  </select>
                ) : (
                  <input
                    id="new-port"
                    type="number"
                    inputMode="numeric"
                    min={1}
                    max={65535}
                    value={inputs.port}
                    onChange={e => edit({ port: e.target.value })}
                  />
                )}
              </div>
            )}
            {showProtocol && (
              <div className="field">
                <label htmlFor="new-protocol">Protocol</label>
                <select
                  id="new-protocol"
                  value={inputs.protocol || lastPlan?.route?.protocol || 'http'}
                  onChange={e => void check({ protocol: e.target.value })}
                >
                  <option value="http">http</option>
                  <option value="https">https</option>
                </select>
              </div>
            )}
          </div>
        )}

        {/* Not disabled while busy: that would drop keyboard focus. */}
        <button
          className={plan?.status === 'ready' ? 'outline-button' : 'primary-button'}
          disabled={!csrf}
          aria-disabled={busy || undefined}
        >
          {checked ? 'Check again' : 'Check'}
        </button>
      </form>

      {inputs.access === 'private' && plan?.access === 'private' && plan.command && plan.undo && (
        <PrivateSteps
          service={plan.subdomain}
          url={plan.url}
          command={plan.command}
          undo={plan.undo}
        />
      )}

      <div className="modal-actions">
        <button type="button" className="outline-button" onClick={onClose}>
          {plan?.command ? 'Done' : 'Cancel'}
        </button>
        {inputs.access === 'public' && plan?.access === 'public' && plan.name && plan.content && (
          <button
            type="button"
            className="primary-button"
            onClick={() => onContinue(plan.name!, plan.content!)}
          >
            Continue to editor <ArrowRight size={16} />
          </button>
        )}
      </div>
    </dialog>
  )
}
