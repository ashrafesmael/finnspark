import { useState } from 'react'
import { useFetch } from '../hooks/useFetch'
import { Modal } from '../components/ui'

/** Confirms an AML screening. A founder's nationality is read from their uploaded
 *  passport or ID; staff choose it only when there is none, or it cannot be used. */
export default function ScreeningModal({ branchId, business, onClose, onScreen }) {
  const countries = useFetch('/screening/countries/')
  const founders = useFetch(`/screening/${branchId}/${business.id}/founders/`)
  const [chosen, setChosen] = useState({})
  const ready = countries.data && founders.data
  const error = countries.error || founders.error
  const saved = (f) => (f.document ? '' : f.nationality || '')

  const submit = (e) => {
    e.preventDefault()
    onScreen(Object.fromEntries(founders.data.map((f) => [f.id, chosen[f.id] ?? saved(f)])))
  }

  return (
    <Modal title={`AML screening — ${business.name}`} onClose={onClose}>
      {error && <div className="alert">{error}</div>}
      {!ready && !error && <p className="sm muted">Loading…</p>}
      {ready && (
        <form onSubmit={submit}>
          {founders.data.length === 0 && <p className="sm muted">This startup has no named founder to screen.</p>}
          {founders.data.map((f) => (
            <div key={f.id} style={{ marginBottom: 12 }}>
              <label className="stacked">{f.name} — nationality{f.document ? '' : ' *'}
                <select required={!f.document} value={chosen[f.id] ?? saved(f)}
                        onChange={(e) => setChosen({ ...chosen, [f.id]: e.target.value })}>
                  <option value="">{f.document ? 'Read from the ID document' : 'Select country…'}</option>
                  {countries.data.map((c) => <option key={c} value={c}>{c}</option>)}
                </select>
              </label>
              <p className="xs muted">
                {f.document
                  ? `Will be read from “${f.document}”. Select it here only if that document cannot be read.`
                  : 'No ID uploaded. Upload a passport or ID under Docs to have it read, or select the nationality shown on it.'}
              </p>
            </div>
          ))}
          <div className="row end modal-foot">
            <button className="btn primary sm" disabled={!founders.data.length}>🛡 Screen</button>
          </div>
        </form>
      )}
    </Modal>
  )
}
