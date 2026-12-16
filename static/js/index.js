const PM_LABEL_PALETTE = [
  '#1976d2',
  '#26a69a',
  '#7e57c2',
  '#ef6c00',
  '#ec407a',
  '#43a047',
  '#00897b',
  '#5c6bc0',
  '#8d6e63',
  '#0288d1',
]
const PM_LABEL_REGEX = /^[A-Za-z0-9 ._-]{1,100}$/
const PM_MAX_LABELS = 20

function defaultPlanLabelColor(name) {
  let digest = 0
  const chars = Array.from(name || '')
  for (let i = 0; i < chars.length; i += 1) {
    digest += chars[i].codePointAt(0) * (i + 1)
  }
  return PM_LABEL_PALETTE[digest % PM_LABEL_PALETTE.length]
}

function parsePlanScheduleToDialog(cadenceType, cronExpression) {
  const defaults = {
    advancedCron: false,
    presetCadence: 'weekly',
    presetWeekday: '5',
    presetMonthDay: 1,
    presetTime: '09:00',
  }
  if (cadenceType === 'cron') {
    return { ...defaults, advancedCron: true }
  }

  const parts = String(cronExpression || '').trim().split(/\s+/)
  if (parts.length !== 5) {
    return { ...defaults, advancedCron: true }
  }

  const [mStr, hStr, dStr, moStr, wStr] = parts
  if (!/^\d+$/.test(mStr) || !/^\d+$/.test(hStr) || moStr !== '*') {
    return { ...defaults, advancedCron: true }
  }

  const m = parseInt(mStr, 10)
  const h = parseInt(hStr, 10)
  if (m < 0 || m > 59 || h < 0 || h > 23) {
    return { ...defaults, advancedCron: true }
  }
  const timeStr = `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`

  if (cadenceType === 'daily' && dStr === '*' && wStr === '*') {
    return { ...defaults, presetCadence: 'daily', presetTime: timeStr }
  }

  if (cadenceType === 'weekly' && dStr === '*' && /^[0-7]$/.test(wStr)) {
    const normWeekday = wStr === '7' ? '0' : wStr
    return {
      ...defaults,
      presetCadence: 'weekly',
      presetWeekday: normWeekday,
      presetTime: timeStr,
    }
  }

  if (cadenceType === 'monthly' && wStr === '*' && /^\d+$/.test(dStr)) {
    const dayNum = parseInt(dStr, 10)
    if (dayNum >= 1 && dayNum <= 31) {
      return {
        ...defaults,
        presetCadence: 'monthly',
        presetMonthDay: dayNum,
        presetTime: timeStr,
      }
    }
  }

  return { ...defaults, advancedCron: true }
}

window.app = Vue.createApp({
  el: '#vue',
  mixins: [windowMixin],
  data() {
    return {
      activeTab: 'plans',
      selectedWallet: null,
      plans: [],
      loadingPlans: false,
      historyLogs: [],
      loadingHistory: false,
      availableCurrencies: [{ code: 'SAT', name: 'Satoshis' }],

      // Table columns
      planColumns: [
        { name: 'is_active', label: 'Active', field: 'is_active', align: 'center' },
        { name: 'name', label: 'Plan Name', field: 'name', align: 'left', sortable: true },
        { name: 'cadence', label: 'Schedule', align: 'left' },
        { name: 'next_run_at', label: 'Next Run', field: 'next_run_at', align: 'left', sortable: true },
        { name: 'recipients', label: 'Recipients & Budget', align: 'left' },
        { name: 'actions', label: 'Actions', align: 'right' },
      ],
      historyColumns: [
        { name: 'executed_at', label: 'Timestamp', field: 'executed_at', align: 'left', sortable: true },
        { name: 'status', label: 'Status', field: 'status', align: 'center' },
        { name: 'triggered_by', label: 'Trigger', field: 'triggered_by', align: 'center' },
        { name: 'total_sats', label: 'Total Debited', field: 'total_sats', align: 'right', sortable: true },
        { name: 'details', label: 'Breakdown', align: 'right' },
      ],

      // Dialog: Create/Edit Plan
      planDialog: {
        show: false,
        saving: false,
        advancedCron: false,
        presetCadence: 'weekly',
        presetWeekday: '5', // Friday
        presetMonthDay: 1,
        presetTime: '09:00',
        filteredLabelOptions: [],
        data: {
          id: null,
          name: '',
          description: '',
          cadence_type: 'weekly',
          cron_expression: '0 9 * * 5',
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
          max_sat_limit: null,
          low_balance_threshold: 0,
          telegram_chat_id: null,
          labels: [],
          items: [],
        },
      },

      // Dialog: Simulation
      simDialog: {
        show: false,
        data: null,
      },

      // Dialog: Execution details breakdown
      detailsDialog: {
        show: false,
        data: null,
      },

      // Settings form
      settingsForm: {
        telegram_bot_token: '',
        telegram_chat_id: '',
        notify_on_success: true,
        notify_on_failure: true,
        notify_on_low_balance: true,
      },
      savingSettings: false,
      testingTelegram: false,
      g: (typeof window !== 'undefined' && window.g) ? window.g : { user: null },
    }
  },

  computed: {
    activeWalletAdminKey() {
      const user = (this.g && this.g.user) || (typeof window !== 'undefined' && window.g && window.g.user)
      if (!this.selectedWallet || !user || !user.wallets) return null
      const w = user.wallets.find(x => x.id === this.selectedWallet)
      return w ? w.adminkey : null
    },

    userWallets() {
      const user = (this.g && this.g.user) || (typeof window !== 'undefined' && window.g && window.g.user)
      return (user && user.wallets) || []
    },

    internalWalletOptions() {
      return this.userWallets
        .filter(w => w.id !== this.selectedWallet)
        .map(w => ({
          label: `${w.name} (${(w.balance_msat ? Math.floor(w.balance_msat / 1000) : 0).toLocaleString()} sats)`,
          value: w.id
        }))
    },

    locationOrigin() {
      return (typeof window !== 'undefined' && window.location) ? window.location.origin : ''
    },

    accountLabelOptions() {
      const user = (this.g && this.g.user) || (typeof window !== 'undefined' && window.g && window.g.user)
      const userLabels = (user && user.extra && Array.isArray(user.extra.labels))
        ? user.extra.labels.map(l => l.name).filter(Boolean)
        : []
      const selected = Array.isArray(this.planDialog.data.labels) ? this.planDialog.data.labels : []
      return Array.from(new Set([...userLabels, ...selected]))
    },
  },

  methods: {
    copyCurl(cmd) {
      LNbits.utils.copyText(cmd, 'Curl command copied to clipboard!')
    },

    onWalletChange() {
      this.fetchPlans()
      this.fetchHistory()
      this.fetchSettings()
    },

    async fetchCurrencies() {
      try {
        const { data } = await LNbits.api.request(
          'GET',
          '/pocketmoney/api/v1/currencies',
        )
        this.availableCurrencies = data
      } catch (err) {
        console.error('Failed to load currencies:', err)
      }
    },

    async fetchPlans() {
      if (!this.activeWalletAdminKey) return
      this.loadingPlans = true
      try {
        const { data } = await LNbits.api.request(
          'GET',
          '/pocketmoney/api/v1/plans',
          this.activeWalletAdminKey,
        )
        this.plans = data
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        this.loadingPlans = false
      }
    },

    async fetchHistory() {
      if (!this.activeWalletAdminKey) return
      this.loadingHistory = true
      try {
        const { data } = await LNbits.api.request(
          'GET',
          '/pocketmoney/api/v1/history',
          this.activeWalletAdminKey,
        )
        this.historyLogs = data
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        this.loadingHistory = false
      }
    },

    async fetchSettings() {
      if (!this.activeWalletAdminKey) return
      try {
        const { data } = await LNbits.api.request(
          'GET',
          '/pocketmoney/api/v1/settings',
          this.activeWalletAdminKey,
        )
        this.settingsForm = {
          telegram_bot_token: data.telegram_bot_token || '',
          telegram_chat_id: data.telegram_chat_id || '',
          notify_on_success: data.notify_on_success !== false,
          notify_on_failure: data.notify_on_failure !== false,
          notify_on_low_balance: data.notify_on_low_balance !== false,
        }
      } catch (err) {
        console.error('Error fetching settings:', err)
      }
    },

    async saveSettings() {
      if (!this.activeWalletAdminKey) return
      this.savingSettings = true
      try {
        await LNbits.api.request(
          'PUT',
          '/pocketmoney/api/v1/settings',
          this.activeWalletAdminKey,
          this.settingsForm,
        )
        Quasar.Notify.create({
          type: 'positive',
          message: 'PocketMoney settings saved successfully!',
        })
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        this.savingSettings = false
      }
    },

    async testTelegram() {
      if (!this.activeWalletAdminKey) return
      if (!this.settingsForm.telegram_bot_token || !this.settingsForm.telegram_chat_id) {
        Quasar.Notify.create({
          type: 'warning',
          message: 'Please fill in both the Bot Token and Chat ID to send a test message.',
        })
        return
      }
      this.testingTelegram = true
      try {
        await LNbits.api.request(
          'POST',
          '/pocketmoney/api/v1/settings/test-telegram',
          this.activeWalletAdminKey,
          {
            telegram_bot_token: this.settingsForm.telegram_bot_token,
            telegram_chat_id: this.settingsForm.telegram_chat_id,
          },
        )
        Quasar.Notify.create({
          type: 'positive',
          message: 'Test Telegram message sent successfully! Check your Telegram.',
        })
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        this.testingTelegram = false
      }
    },

    getLabelColor(name) {
      const user = (this.g && this.g.user) || (typeof window !== 'undefined' && window.g && window.g.user)
      const found = (user && user.extra && Array.isArray(user.extra.labels))
        ? user.extra.labels.find(l => l.name === name)
        : null
      return (found && found.color) ? found.color : defaultPlanLabelColor(name)
    },

    isLightLabelColor(hex) {
      const clean = String(hex || '').replace('#', '')
      if (clean.length !== 6) return false
      const r = parseInt(clean.slice(0, 2), 16)
      const g = parseInt(clean.slice(2, 4), 16)
      const b = parseInt(clean.slice(4, 6), 16)
      return (r * 299 + g * 587 + b * 114) / 1000 > 165
    },

    filterPlanLabels(val, update) {
      update(
        () => {
          const needle = String(val || '').trim().toLowerCase()
          this.planDialog.filteredLabelOptions = needle
            ? this.accountLabelOptions.filter(opt => opt.toLowerCase().includes(needle))
            : [...this.accountLabelOptions]
        },
        ref => {
          if (val !== '' && ref && typeof ref.setOptionIndex === 'function') {
            ref.setOptionIndex(-1)
          }
        },
      )
    },

    onCreatePlanLabel(inputValue, doneFn) {
      const trimmed = String(inputValue || '').trim()
      if (!trimmed) return
      if (!PM_LABEL_REGEX.test(trimmed)) {
        Quasar.Notify.create({
          type: 'warning',
          message: "Invalid label: use letters, digits, spaces, '.', '_', or '-' (max 100 chars).",
        })
        return
      }
      const existing = Array.isArray(this.planDialog.data.labels) ? this.planDialog.data.labels : []
      if (!existing.includes(trimmed) && existing.length >= PM_MAX_LABELS) {
        Quasar.Notify.create({
          type: 'warning',
          message: `At most ${PM_MAX_LABELS} labels allowed per plan.`,
        })
        return
      }
      doneFn(trimmed, 'add-unique')
      if (
        Array.isArray(this.planDialog.filteredLabelOptions) &&
        !this.planDialog.filteredLabelOptions.includes(trimmed)
      ) {
        this.planDialog.filteredLabelOptions.push(trimmed)
      }
    },

    syncLabelsToUserExtra(labels) {
      if (!Array.isArray(labels) || !labels.length) return
      const user = (this.g && this.g.user) || (typeof window !== 'undefined' && window.g && window.g.user)
      if (!user) return
      if (!user.extra) user.extra = {}
      if (!Array.isArray(user.extra.labels)) user.extra.labels = []
      const known = new Set(user.extra.labels.map(l => l.name))
      for (const name of labels) {
        if (name && !known.has(name)) {
          user.extra.labels.push({
            name,
            color: defaultPlanLabelColor(name),
            description: '',
          })
          known.add(name)
        }
      }
    },

    openPlanDialog(plan = null) {
      if (plan) {
        const hydratedSchedule = parsePlanScheduleToDialog(
          plan.cadence_type,
          plan.cron_expression,
        )
        this.planDialog.advancedCron = hydratedSchedule.advancedCron
        this.planDialog.presetCadence = hydratedSchedule.presetCadence
        this.planDialog.presetWeekday = hydratedSchedule.presetWeekday
        this.planDialog.presetMonthDay = hydratedSchedule.presetMonthDay
        this.planDialog.presetTime = hydratedSchedule.presetTime

        this.planDialog.data = {
          id: plan.id,
          name: plan.name,
          description: plan.description || '',
          cadence_type: plan.cadence_type,
          cron_expression: plan.cron_expression,
          timezone: plan.timezone || 'UTC',
          max_sat_limit: plan.max_sat_limit ?? null,
          low_balance_threshold: plan.low_balance_threshold || 0,
          telegram_chat_id: plan.telegram_chat_id ?? null,
          labels: Array.isArray(plan.labels) ? [...plan.labels] : [],
          items: (plan.items || []).map(i => {
            const isOwnWallet = (this.g.user && this.g.user.wallets || []).some(w => w.id === i.recipient)
            const isExternalLn = i.recipient_type === 'lightning_address' || i.recipient_type === 'lnurl' || (i.recipient && (i.recipient.includes('@') || i.recipient.toLowerCase().startsWith('lnurl')))
            let mode = 'manual'
            if (isOwnWallet) {
              mode = 'wallet'
            } else if (!isExternalLn) {
              mode = 'peer_wallet'
            }
            return {
              label: i.label,
              recipient: i.recipient,
              recipientMode: mode,
              peerVerifying: false,
              peerVerified: mode === 'peer_wallet' ? true : null,
              peerVerifyReason: '',
              amount: i.amount,
              currency: i.currency,
              memo: i.memo || '',
              max_sat_limit: i.max_sat_limit,
            }
          }),
        }
      } else {
        this.planDialog.data = {
          id: null,
          name: '',
          description: '',
          cadence_type: 'weekly',
          cron_expression: '0 9 * * 5',
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
          max_sat_limit: null,
          low_balance_threshold: 0,
          telegram_chat_id: null,
          labels: [],
          items: [
            {
              label: '',
              recipient: '',
              recipientMode: 'wallet',
              peerVerifying: false,
              peerVerified: null,
              peerVerifyReason: '',
              amount: 4,
              currency: 'EUR',
              memo: '',
            },
          ],
        }
        this.planDialog.advancedCron = false
        this.planDialog.presetCadence = 'weekly'
        this.planDialog.presetWeekday = '5'
        this.planDialog.presetMonthDay = 1
        this.planDialog.presetTime = '09:00'
      }
      this.planDialog.filteredLabelOptions = [...this.accountLabelOptions]
      this.planDialog.show = true
    },

    addRecipientRow() {
      this.planDialog.data.items.push({
        label: '',
        recipient: '',
        recipientMode: 'wallet',
        peerVerifying: false,
        peerVerified: null,
        peerVerifyReason: '',
        amount: 1000,
        currency: 'SAT',
        memo: '',
        max_sat_limit: null,
      })
    },

    onRecipientModeChange(item) {
      item.recipient = ''
      item.peerVerifying = false
      item.peerVerified = null
      item.peerVerifyReason = ''
    },

    onPeerWalletInput(item) {
      item.peerVerified = null
      item.peerVerifyReason = ''
    },

    async verifyPeerWallet(item) {
      const target = (item.recipient || '').trim()
      if (!target || !this.activeWalletAdminKey) {
        item.peerVerified = null
        item.peerVerifyReason = ''
        return
      }
      if (target === this.selectedWallet) {
        item.peerVerified = false
        item.peerVerifyReason = 'Target wallet cannot be the same as the funding wallet.'
        return
      }
      item.peerVerifying = true
      try {
        const { data } = await LNbits.api.request(
          'GET',
          `/pocketmoney/api/v1/wallets/verify/${encodeURIComponent(target)}`,
          this.activeWalletAdminKey,
        )
        item.peerVerified = Boolean(data.valid)
        item.peerVerifyReason = data.reason || ''
      } catch (err) {
        item.peerVerified = false
        item.peerVerifyReason = 'Could not verify Wallet ID.'
      } finally {
        item.peerVerifying = false
      }
    },

    onInternalWalletSelected(item, walletId) {
      if (!walletId || !this.g.user || !this.g.user.wallets) return
      const w = this.g.user.wallets.find(x => x.id === walletId)
      if (w && (!item.label || item.label.trim() === '')) {
        item.label = w.name
      }
    },

    removeRecipientRow(idx) {
      this.planDialog.data.items.splice(idx, 1)
    },

    updateCronFromPresets() {
      if (this.planDialog.advancedCron) return
      const [hh, mm] = (this.planDialog.presetTime || '09:00').split(':')
      const m = parseInt(mm || '0', 10)
      const h = parseInt(hh || '9', 10)

      if (this.planDialog.presetCadence === 'daily') {
        this.planDialog.data.cron_expression = `${m} ${h} * * *`
        this.planDialog.data.cadence_type = 'daily'
      } else if (this.planDialog.presetCadence === 'weekly') {
        const w = this.planDialog.presetWeekday || '5'
        this.planDialog.data.cron_expression = `${m} ${h} * * ${w}`
        this.planDialog.data.cadence_type = 'weekly'
      } else if (this.planDialog.presetCadence === 'monthly') {
        const rawDay = parseInt(this.planDialog.presetMonthDay, 10)
        const d = Number.isNaN(rawDay) ? 1 : Math.min(31, Math.max(1, rawDay))
        this.planDialog.presetMonthDay = d
        this.planDialog.data.cron_expression = `${m} ${h} ${d} * *`
        this.planDialog.data.cadence_type = 'monthly'
      }
    },

    async submitPlanForm() {
      if (!this.activeWalletAdminKey) return
      if (!this.planDialog.data.name) return

      this.planDialog.saving = true
      try {
        const peerItems = (this.planDialog.data.items || []).filter(
          i => i.recipientMode === 'peer_wallet',
        )
        if (peerItems.length) {
          await Promise.all(
            peerItems
              .filter(i => i.peerVerified !== true)
              .map(i => this.verifyPeerWallet(i)),
          )
          const invalidPeer = peerItems.find(i => i.peerVerified === false)
          if (invalidPeer) {
            Quasar.Notify.create({
              type: 'warning',
              message: `${invalidPeer.label || 'Recipient'}: ${invalidPeer.peerVerifyReason || 'Invalid Peer Wallet ID'}`,
            })
            return
          }
        }

        if (!this.planDialog.advancedCron) {
          this.updateCronFromPresets()
        } else {
          this.planDialog.data.cadence_type = 'cron'
        }

        // Normalize cleared optional numeric inputs so Quasar '' values never trigger HTTP 422
        const rawCap = this.planDialog.data.max_sat_limit
        this.planDialog.data.max_sat_limit =
          rawCap === '' || rawCap === null || rawCap === undefined || Number.isNaN(Number(rawCap))
            ? null
            : parseInt(rawCap, 10)

        const rawLow = this.planDialog.data.low_balance_threshold
        this.planDialog.data.low_balance_threshold =
          rawLow === '' || rawLow === null || rawLow === undefined || Number.isNaN(Number(rawLow))
            ? 0
            : Math.max(0, parseInt(rawLow, 10))

        this.planDialog.data.labels = Array.isArray(this.planDialog.data.labels)
          ? this.planDialog.data.labels.map(l => String(l || '').trim()).filter(Boolean)
          : []

        if (this.planDialog.data.id) {
          await LNbits.api.request(
            'PUT',
            `/pocketmoney/api/v1/plans/${this.planDialog.data.id}`,
            this.activeWalletAdminKey,
            this.planDialog.data,
          )
          Quasar.Notify.create({ type: 'positive', message: 'Plan updated successfully!' })
        } else {
          await LNbits.api.request(
            'POST',
            '/pocketmoney/api/v1/plans',
            this.activeWalletAdminKey,
            this.planDialog.data,
          )
          Quasar.Notify.create({ type: 'positive', message: 'Plan created successfully!' })
        }
        this.syncLabelsToUserExtra(this.planDialog.data.labels)
        this.planDialog.show = false
        await this.fetchPlans()
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        this.planDialog.saving = false
      }
    },

    async togglePlanActive(plan) {
      if (plan._toggling) return
      const targetState = Boolean(plan.is_active)
      if (!this.activeWalletAdminKey) {
        plan.is_active = !targetState
        return
      }
      plan._toggling = true
      try {
        const { data } = await LNbits.api.request(
          'PUT',
          `/pocketmoney/api/v1/plans/${plan.id}`,
          this.activeWalletAdminKey,
          { is_active: targetState },
        )
        if (data) {
          if (data.next_run_at) plan.next_run_at = data.next_run_at
          if (typeof data.is_active === 'boolean') plan.is_active = data.is_active
        }
        const nextRunHint =
          plan.is_active && plan.next_run_at
            ? ` Next run: ${this.formatDateTime(plan.next_run_at)}.`
            : ''
        Quasar.Notify.create({
          type: 'info',
          message: `Plan ${plan.name} is now ${plan.is_active ? 'Active' : 'Paused'}.${nextRunHint}`,
        })
      } catch (err) {
        LNbits.utils.notifyApiError(err)
        plan.is_active = !targetState
      } finally {
        plan._toggling = false
      }
    },

    runPlanNow(plan) {
      Quasar.Dialog.create({
        title: 'Execute Allowance Plan Now?',
        message: `Are you sure you want to trigger '${plan.name}' immediately? This will debit your wallet and transfer funds to all ${plan.items.length} recipient(s).`,
        cancel: true,
        persistent: true,
        ok: { label: 'Yes, Pay Now', color: 'positive', unelevated: true },
      }).onOk(async () => {
        try {
          Quasar.Loading.show({ message: `Executing ${plan.name}...` })
          const { data } = await LNbits.api.request(
            'POST',
            `/pocketmoney/api/v1/plans/${plan.id}/run`,
            this.activeWalletAdminKey,
          )
          if (data.status === 'success') {
            Quasar.Notify.create({
              type: 'positive',
              message: `Successfully executed '${plan.name}'! Total: ${data.total_sats.toLocaleString()} sats.`,
            })
          } else {
            Quasar.Notify.create({
              type: 'warning',
              message: `Plan execution status: ${data.status.toUpperCase()}. Reason: ${data.error_message || 'Check logs'}`,
            })
          }
          await this.fetchPlans()
          await this.fetchHistory()
        } catch (err) {
          LNbits.utils.notifyApiError(err)
        } finally {
          Quasar.Loading.hide()
        }
      })
    },

    async simulatePlan(plan) {
      if (!this.activeWalletAdminKey) return
      try {
        Quasar.Loading.show({ message: 'Running dry-run simulation...' })
        const { data } = await LNbits.api.request(
          'POST',
          `/pocketmoney/api/v1/plans/${plan.id}/simulate`,
          this.activeWalletAdminKey,
        )
        this.simDialog.data = data
        this.simDialog.show = true
      } catch (err) {
        LNbits.utils.notifyApiError(err)
      } finally {
        Quasar.Loading.hide()
      }
    },

    copyWebhookUrl(plan) {
      const url = `${window.location.origin}/pocketmoney/api/v1/webhook/${plan.webhook_token}`
      LNbits.utils.copyText(url, 'Webhook trigger URL copied to clipboard!')
    },

    deletePlan(plan) {
      Quasar.Dialog.create({
        title: 'Delete Plan?',
        message: `Permanently delete '${plan.name}'? This cannot be undone.`,
        cancel: true,
        persistent: true,
        ok: { label: 'Delete', color: 'negative', flat: true },
      }).onOk(async () => {
        try {
          await LNbits.api.request(
            'DELETE',
            `/pocketmoney/api/v1/plans/${plan.id}`,
            this.activeWalletAdminKey,
          )
          Quasar.Notify.create({ type: 'positive', message: 'Plan deleted.' })
          await this.fetchPlans()
        } catch (err) {
          LNbits.utils.notifyApiError(err)
        }
      })
    },

    openDetailsDialog(log) {
      this.detailsDialog.data = log
      this.detailsDialog.show = true
    },

    formatCadence(plan) {
      // Name the plan timezone when it differs from the viewer's.
      const tz =
        plan.timezone && plan.timezone !== Intl.DateTimeFormat().resolvedOptions().timeZone
          ? ` (${plan.timezone})`
          : ''
      if (plan.cadence_type === 'cron') return `Cron: ${plan.cron_expression}${tz}`
      const parsed = parsePlanScheduleToDialog(plan.cadence_type, plan.cron_expression)
      if (parsed.advancedCron) {
        return `Cron: ${plan.cron_expression}${tz}`
      }
      const timeStr = parsed.presetTime
      if (plan.cadence_type === 'daily') return `Daily at ${timeStr}${tz}`
      if (plan.cadence_type === 'weekly') {
        const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
        const dayIdx = parseInt(parsed.presetWeekday, 10) % 7
        const dayName = days[dayIdx] || 'Fri'
        return `Weekly (${dayName} ${timeStr})${tz}`
      }
      if (plan.cadence_type === 'monthly') {
        return `Monthly (Day ${parsed.presetMonthDay} at ${timeStr})${tz}`
      }
      return plan.cron_expression
    },

    formatDateTime(dtStr) {
      if (!dtStr) return 'N/A'
      return Quasar.date.formatDate(new Date(dtStr), 'YYYY-MM-DD HH:mm')
    },

    formatRelativeTime(dtStr) {
      if (!dtStr) return ''
      const target = new Date(dtStr).getTime()
      const now = Date.now()
      const diffMs = target - now
      if (diffMs <= 0) return 'Due now'
      const mins = Math.floor(diffMs / 60000)
      if (mins < 60) return `in ${mins} min(s)`
      const hours = Math.floor(mins / 60)
      if (hours < 24) return `in ${hours} hour(s)`
      const days = Math.floor(hours / 24)
      return `in ${days} day(s)`
    },

    formatItemsSummary(items) {
      if (!items || !items.length) return 'No items'
      return items.map(i => `${i.label} (${i.amount} ${i.currency})`).join(', ')
    },
  },

  created() {
    if (this.g.user && this.g.user.wallets && this.g.user.wallets.length) {
      this.selectedWallet = this.g.user.wallets[0].id
    }
    this.fetchCurrencies()
    this.fetchPlans()
    this.fetchHistory()
    this.fetchSettings()
  },
})
