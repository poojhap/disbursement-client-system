<script setup>
import { computed, onMounted, ref } from 'vue'

const page = ref('queue')
const requests = ref([])
const loading = ref(false)
const busy = ref(false)
const notice = ref('')
const error = ref('')
const filter = ref('all')
const search = ref('')
const selected = ref(null)
const events = ref([])
const payments = ref([])
const reviewActor = ref('')
const reviewRole = ref('operations')
const reviewOutcome = ref('confirmed')
const escalationRoute = ref('Supervisor approval')
const escalationActor = ref('')
const businessDate = ref('')
const closeDate = ref('')
const closeActor = ref('')
let nextKey = 1

function blankRequest() {
  return {
    key: nextKey++, payeeId: '', enteredBy: '', amount: '', payeeType: '',
    payeeAge: '', contactState: '', contactDays: '', restricted: '',
    exploitation: '', method: '',
  }
}

const entries = ref([blankRequest()])

const counts = computed(() => ({
  total: requests.value.length,
  awaiting: requests.value.filter(r => r.route && !r.released_at).length,
  hold: requests.value.filter(r => r.route === 'Hold' && !r.released_at).length,
  released: requests.value.filter(r => r.released_at).length,
}))

const filtered = computed(() => {
  const term = search.value.trim().toLowerCase()
  return [...requests.value].reverse().filter(r => {
    const matchesText = !term || [r.id, r.payee_id, r.business_date, r.reason]
      .some(value => String(value ?? '').toLowerCase().includes(term))
    const matchesFilter = filter.value === 'all'
      || (filter.value === 'unrouted' && !r.route)
      || (filter.value === 'awaiting' && r.route && !r.released_at)
      || (filter.value === 'hold' && r.route === 'Hold' && !r.released_at)
      || (filter.value === 'released' && r.released_at)
    return matchesText && matchesFilter
  })
})

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  let result
  try {
    result = await response.json()
  } catch {
    throw new Error(`The server returned an invalid response (HTTP ${response.status}).`)
  }
  if (!response.ok) throw new Error(result.error || `Request failed (HTTP ${response.status}).`)
  return result
}

async function refresh() {
  loading.value = true
  try {
    requests.value = (await api('/requests')).requests
    if (selected.value) {
      const current = requests.value.find(item => item.id === selected.value.id)
      if (current) selected.value = current
    }
  } catch (err) {
    error.value = `Could not load requests: ${err.message}`
  } finally {
    loading.value = false
  }
}

async function selectRequest(item) {
  selected.value = item
  events.value = []
  payments.value = []
  try {
    const [history, linkedPayments] = await Promise.all([
      api(`/requests/${item.id}/events`),
      api(`/requests/${item.id}/payments`),
    ])
    if (selected.value?.id === item.id) {
      events.value = history.events
      payments.value = linkedPayments.payments
    }
  } catch (err) {
    if (selected.value?.id === item.id) error.value = `Could not load request details: ${err.message}`
  }
}

function parsedDays(value, label) {
  if (value === '') return null
  const number = Number(value)
  if (!Number.isSafeInteger(number) || number < 0 || !/^\d+$/.test(value)) {
    throw new Error(`${label} must be a nonnegative whole number.`)
  }
  return number
}

function routingInputs(entry) {
  const data = {
    amount: entry.amount.trim() || null,
    payee_type: entry.payeeType || null,
    payee_age_days: parsedDays(entry.payeeAge, 'Payee age'),
    account_restricted: entry.restricted === '' ? null : entry.restricted === 'yes',
    exploitation_concern: entry.exploitation === '' ? null : entry.exploitation === 'yes',
    method: entry.method || null,
  }
  if (entry.contactState === 'none') data.days_since_contact_change = null
  if (entry.contactState === 'known') {
    const days = parsedDays(entry.contactDays, 'Contact change age')
    if (days === null) throw new Error('Enter the days since contact change, or select no change on record.')
    data.days_since_contact_change = days
  }
  return data
}

async function submitBatch() {
  if (busy.value) return
  error.value = ''
  notice.value = ''
  try {
    const payload = {
      business_date: businessDate.value,
      requests: entries.value.map(entry => ({
        payee_id: entry.payeeId,
        entered_by: entry.enteredBy,
        inputs: routingInputs(entry),
      })),
    }
    busy.value = true
    const result = await api('/requests/batch', payload)
    notice.value = `Batch submitted. Request IDs: ${result.request_ids.join(', ')}. Routing happens when the date closes.`
    closeDate.value = businessDate.value
    entries.value = [blankRequest()]
    page.value = 'queue'
    await refresh()
  } catch (err) {
    error.value = `Batch submission could not be confirmed: ${err.message} Refresh the queue before retrying; a retry may create duplicates.`
  } finally {
    busy.value = false
  }
}

async function closeBusinessDate() {
  if (busy.value) return
  if (!window.confirm(`Close ${closeDate.value}? No more requests can be submitted for this date.`)) return
  error.value = ''
  notice.value = ''
  busy.value = true
  try {
    await api(`/business-dates/${encodeURIComponent(closeDate.value)}/close`, { actor: closeActor.value })
    notice.value = `Business date ${closeDate.value} closed and routed.`
    await refresh()
    if (selected.value) await selectRequest(selected.value)
  } catch (err) {
    error.value = `The date closure could not be confirmed: ${err.message} Refresh the queue before retrying.`
  } finally {
    busy.value = false
  }
}

async function performAction(action, body) {
  if (busy.value || !selected.value) return
  const id = selected.value.id
  error.value = ''
  notice.value = ''
  busy.value = true
  try {
    await api(`/requests/${id}/${action}`, body)
    notice.value = action === 'review' ? 'Review recorded for the entire payee/date group.' : 'Group route escalated.'
    await refresh()
    if (selected.value?.id === id) {
      configureReview(selected.value)
      await selectRequest(selected.value)
    }
  } catch (err) {
    error.value = `The ${action} could not be confirmed: ${err.message} Refresh before retrying.`
  } finally {
    busy.value = false
  }
}

function configureReview(item) {
  escalationRoute.value = item.route === 'Callback' ? 'Supervisor approval' : 'Hold'
  if (item.route === 'Supervisor approval') {
    reviewRole.value = 'supervisor'
    reviewOutcome.value = 'approved'
  } else if (item.route === 'Hold') {
    reviewRole.value = 'compliance'
    reviewOutcome.value = 'lifted'
  } else {
    reviewRole.value = 'operations'
    reviewOutcome.value = 'confirmed'
  }
}

function openRequest(item) {
  error.value = ''
  configureReview(item)
  selectRequest(item)
}

function status(item) {
  if (item.released_at) return 'Released'
  if (!item.route) return 'Not routed'
  return item.route === 'Hold' ? 'On hold' : 'Review required'
}

function badge(item) {
  if (item.released_at) return 'released'
  if (!item.route) return 'unrouted'
  return item.route === 'Hold' ? 'hold' : 'review'
}

onMounted(refresh)
</script>

<template>
  <div class="app-shell">
    <aside class="sidebar">
      <a class="brand" href="/" aria-label="Disbursement Workbench home">
        <span class="brand-mark">D</span>
        <span><strong>DISBURSE</strong><small>OPERATIONS WORKBENCH</small></span>
      </a>
      <p class="nav-label">WORKSPACE</p>
      <nav aria-label="Main navigation">
        <button :class="{ active: page === 'queue' }" @click="page = 'queue'"><span class="nav-icon">▦</span> Request queue</button>
        <button :class="{ active: page === 'new' }" @click="page = 'new'"><span class="nav-icon">＋</span> New batch</button>
      </nav>
      <div class="sidebar-note">
        <span class="sidebar-dot"></span>
        <div><strong>Simulation environment</strong><p>No real payments or identity checks. Use synthetic data only.</p></div>
      </div>
    </aside>

    <main class="main">
      <header class="topbar">
        <div><span class="eyebrow">CLIENT OPERATIONS</span><span class="top-separator">/</span><span>{{ page === 'queue' ? 'Request queue' : 'New batch' }}</span></div>
        <span class="environment"><span></span> DEMO MODE</span>
      </header>

      <div class="content">
        <div v-if="error && !selected" class="alert error" role="alert"><span>{{ error }}</span><button aria-label="Dismiss error" @click="error = ''">×</button></div>
        <div v-if="notice && !selected" class="alert success" role="status"><span>{{ notice }}</span><button aria-label="Dismiss message" @click="notice = ''">×</button></div>

        <template v-if="page === 'queue'">
          <div class="page-heading">
            <div><p class="eyebrow accent">DISBURSEMENT MANAGEMENT</p><h1>Request queue</h1><p class="subtitle">Monitor, review, and release disbursement requests.</p></div>
            <button class="button primary" @click="page = 'new'"><span>＋</span> New batch</button>
          </div>

          <div class="metrics">
            <div class="metric"><span>Total requests</span><strong>{{ counts.total }}</strong><small>All submitted requests</small></div>
            <div class="metric"><span>Awaiting review</span><strong>{{ counts.awaiting }}</strong><small>Pending action</small></div>
            <div class="metric"><span>On hold</span><strong>{{ counts.hold }}</strong><small>Requires investigation</small></div>
            <div class="metric"><span>Released</span><strong>{{ counts.released }}</strong><small>Simulated payments</small></div>
          </div>

          <section class="close-bar" aria-labelledby="close-title">
            <div class="close-intro"><span class="section-icon">✓</span><div><h2 id="close-title">Close a business date</h2><p>Route all requests for a date once submissions are complete.</p></div></div>
            <form class="close-form" @submit.prevent="closeBusinessDate">
              <label><span class="sr-only">Business date to close</span><input v-model="closeDate" type="date" required></label>
              <label><span class="sr-only">Closing actor</span><input v-model="closeActor" placeholder="Closing actor" required></label>
              <button class="button dark" :disabled="busy">Close date</button>
            </form>
          </section>

          <section class="panel queue-panel">
            <div class="panel-heading"><div><h2>All requests <span class="count">{{ filtered.length }}</span></h2><p>Review the latest submissions and their routing status.</p></div><button class="button ghost" :disabled="loading" @click="refresh">↻ Refresh</button></div>
            <div class="toolbar">
              <label class="search"><span>⌕</span><span class="sr-only">Search requests</span><input v-model="search" placeholder="Search payee, ID, date or reason"></label>
              <label><span class="sr-only">Filter requests</span><select v-model="filter"><option value="all">All statuses</option><option value="unrouted">Not routed</option><option value="awaiting">Awaiting review</option><option value="hold">On hold</option><option value="released">Released</option></select></label>
            </div>
            <div class="table-wrap">
              <table>
                <thead><tr><th>REQUEST</th><th>PAYEE</th><th>BUSINESS DATE</th><th>AMOUNT</th><th>ROUTE / REASON</th><th>STATUS</th><th><span class="sr-only">Details</span></th></tr></thead>
                <tbody>
                  <tr v-for="item in filtered" :key="item.id">
                    <td><strong class="request-id">#{{ item.id }}</strong></td>
                    <td>{{ item.payee_id }}</td>
                    <td>{{ item.business_date }}</td>
                    <td class="amount">${{ item.submitted_inputs?.amount ?? '—' }}<small v-if="item.combined_amount">Group: ${{ item.combined_amount }}</small></td>
                    <td><span>{{ item.route || 'Pending close' }}</span><small>{{ item.reason || '—' }}</small></td>
                    <td><span class="badge" :class="badge(item)"><i></i>{{ status(item) }}</span></td>
                    <td><button class="text-button" @click="openRequest(item)">View <span>→</span></button></td>
                  </tr>
                </tbody>
              </table>
              <div v-if="!filtered.length" class="empty"><div class="empty-icon">▤</div><strong>{{ loading ? 'Loading requests...' : 'No requests to display' }}</strong><p>{{ requests.length ? 'Try another search or filter.' : 'Submit a batch to start the workflow.' }}</p></div>
            </div>
            <div class="table-footer"><span>Showing {{ filtered.length }} of {{ requests.length }} requests</span><span>Data persisted in SQLite</span></div>
          </section>

          <div class="page-footnote"><span>◈</span> Synthetic demonstration only <span>·</span> Payments are not transferred</div>
        </template>

        <template v-else>
          <div class="page-heading"><div><p class="eyebrow accent">REQUEST INTAKE</p><h1>New batch</h1><p class="subtitle">Enter one or more requests for the same business date.</p></div><button class="button ghost" @click="page = 'queue'">← Back to queue</button></div>
          <div class="info-banner"><strong>Before you begin</strong><span>Requests to the same payee on the same business date are combined for routing. Missing routing facts will result in a data hold.</span></div>
          <form @submit.prevent="submitBatch">
            <section class="panel form-panel">
              <div class="section-heading"><span class="step-number">01</span><div><h2>Batch details</h2><p>All requests in this batch share a business date.</p></div></div>
              <div class="form-grid batch-grid"><label>Business date <span class="required">*</span><input v-model="businessDate" type="date" required><small>Use an open date that has not been closed.</small></label></div>
            </section>

            <section v-for="(entry, index) in entries" :key="entry.key" class="panel form-panel">
              <div class="section-heading between"><div class="section-title"><span class="step-number">{{ String(index + 2).padStart(2, '0') }}</span><div><h2>Request {{ index + 1 }}</h2><p>Provide the payee and the facts used for review routing.</p></div></div><button v-if="entries.length > 1" type="button" class="text-button remove" @click="entries.splice(index, 1)">Remove</button></div>
              <div class="form-grid">
                <label>Payee ID <span class="required">*</span><input v-model="entry.payeeId" placeholder="e.g. payee-123" required><small>Use the same ID for the same payee.</small></label>
                <label>Entered by <span class="required">*</span><input v-model="entry.enteredBy" placeholder="e.g. entry-user" required><small>Operator who entered this request.</small></label>
                <label>Amount (USD)<input v-model="entry.amount" inputmode="decimal" placeholder="e.g. 10000.00"><small>Positive amount, with two decimal places.</small></label>
                <label>Payment method<select v-model="entry.method"><option value="">Unknown / missing</option><option value="wire">Wire</option><option value="ach">ACH</option><option value="check">Check</option></select></label>
                <label>Payee type<select v-model="entry.payeeType"><option value="">Unknown / missing</option><option value="first_party">First party</option><option value="third_party">Third party</option></select></label>
                <label>Payee age (days)<input v-model="entry.payeeAge" type="number" min="0" max="9007199254740991" step="1" placeholder="e.g. 30"><small>Calendar days; 0 means today or one-time.</small></label>
                <label>Contact change<select v-model="entry.contactState"><option value="">Unknown / missing</option><option value="none">No change on record</option><option value="known">Change on record</option></select></label>
                <label v-if="entry.contactState === 'known'">Days since contact change<input v-model="entry.contactDays" type="number" min="0" max="9007199254740991" step="1" placeholder="e.g. 15" required></label>
                <label>Account restricted?<select v-model="entry.restricted"><option value="">Unknown / missing</option><option value="no">No</option><option value="yes">Yes</option></select></label>
                <label>Exploitation concern?<select v-model="entry.exploitation"><option value="">Unknown / missing</option><option value="no">No</option><option value="yes">Yes</option></select></label>
              </div>
            </section>
            <div class="form-actions"><button type="button" class="button secondary" @click="entries.push(blankRequest())">＋ Add another request</button><button class="button primary" :disabled="busy">{{ busy ? 'Submitting...' : 'Submit batch →' }}</button></div>
          </form>
        </template>
      </div>
    </main>

    <div v-if="selected" class="drawer-overlay" @click.self="selected = null">
      <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="detail-title">
        <div class="drawer-header"><div><span class="eyebrow accent">REQUEST DETAILS</span><h2 id="detail-title">Request #{{ selected.id }}</h2></div><button class="close-button" aria-label="Close details" @click="selected = null">×</button></div>
        <div class="drawer-body">
          <div v-if="error" class="alert error" role="alert"><span>{{ error }}</span><button aria-label="Dismiss error" @click="error = ''">×</button></div>
          <div v-if="notice" class="alert success" role="status"><span>{{ notice }}</span><button aria-label="Dismiss message" @click="notice = ''">×</button></div>
          <div class="detail-status"><span class="badge" :class="badge(selected)"><i></i>{{ status(selected) }}</span><span>{{ selected.business_date }}</span></div>
          <h3>Routing overview</h3>
          <dl class="details"><div><dt>Payee</dt><dd>{{ selected.payee_id }}</dd></div><div><dt>Entered by</dt><dd>{{ selected.entered_by }}</dd></div><div><dt>Request amount</dt><dd>{{ selected.submitted_inputs?.amount ?? 'Missing' }}</dd></div><div><dt>Combined amount</dt><dd>{{ selected.combined_amount ?? 'Not available' }}</dd></div><div><dt>Route</dt><dd>{{ selected.route || 'Pending close' }}</dd></div><div><dt>Reason code</dt><dd>{{ selected.reason || '—' }}</dd></div><div><dt>Released by</dt><dd>{{ selected.released_by || '—' }}</dd></div><div><dt>Procedure / variant</dt><dd>{{ selected.procedure_version }} / {{ selected.policy_variant || '—' }}</dd></div></dl>

          <div v-if="selected.route && !selected.released_at" class="action-card">
            <h3>Record review</h3>
            <p v-if="selected.reason === 'HLD-DATA'" class="muted">Data holds cannot be lifted in this application.</p>
            <form v-else class="stack" @submit.prevent="performAction('review', { actor: reviewActor, role: reviewRole, outcome: reviewOutcome })">
              <p class="muted">This action applies to all requests for this payee and date.</p>
              <label>Actor<input v-model="reviewActor" required placeholder="Reviewer name"></label>
              <template v-if="selected.route === 'Callback'"><label>Outcome<select v-model="reviewOutcome"><option value="confirmed">Confirmed</option><option value="failed">Failed</option><option value="unanswered">Unanswered</option></select></label><p class="muted">Operations must call the previously recorded number and confirm payee and amount.</p></template>
              <template v-else-if="selected.route === 'Hold'"><label>Role<select v-model="reviewRole"><option value="compliance">Compliance</option><option value="legal">Legal</option></select></label><p class="muted">Lifting the hold releases this group.</p></template>
              <p v-else class="muted">A supervisor other than any entrant must approve.</p>
              <button class="button primary" :disabled="busy">Submit {{ selected.route === 'Supervisor approval' ? 'approval' : selected.route === 'Hold' ? 'hold lift' : 'callback' }}</button>
            </form>
          </div>
          <div v-if="selected.route && selected.route !== 'Hold' && !selected.released_at" class="action-card">
            <h3>Escalate route</h3><p class="muted">Routes can only be raised, never lowered.</p>
            <form class="stack" @submit.prevent="performAction('escalate', { actor: escalationActor, route: escalationRoute })">
              <label>Actor<input v-model="escalationActor" required placeholder="Actor name"></label>
              <label>New route<select v-model="escalationRoute"><option value="Supervisor approval" v-if="selected.route === 'Callback'">Supervisor approval</option><option value="Hold">Hold</option></select></label>
              <button class="button secondary" :disabled="busy">Escalate group</button>
            </form>
          </div>
          <h3>Simulated payments</h3>
          <div v-if="payments.length" class="payment" v-for="payment in payments" :key="payment.id"><div><strong>{{ payment.method }} · ${{ payment.amount }}</strong><small>Payment #{{ payment.id }} · {{ payment.status }}</small></div></div>
          <p v-else class="muted">No simulated payment for this request yet.</p>
          <h3>Audit history</h3>
          <ol v-if="events.length" class="timeline"><li v-for="event in events" :key="event.id"><strong>{{ event.action }}</strong><span>{{ event.actor }} · {{ event.occurred_at }}</span><small v-if="event.reason">{{ event.route }} / {{ event.reason }}</small></li></ol>
          <p v-else class="muted">No events loaded.</p>
          <details class="input-details"><summary>View submitted inputs</summary><pre>{{ JSON.stringify(selected.submitted_inputs, null, 2) }}</pre></details>
        </div>
      </aside>
    </div>
  </div>
</template>
