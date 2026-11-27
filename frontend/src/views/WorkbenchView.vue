<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button
          v-if="meta.key === 'craftsman_assign'"
          class="btn primary"
          data-testid="batch-checkin-open"
          type="button"
          @click="openBatchCheckIn"
        >
          批量签到（批量确认班组到岗）
        </button>
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in rows"
          :key="String(row.id)"
          :data-testid="`row-${row.id}`"
          :data-status="String(row.status)"
        >
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <input
              v-if="meta.key === 'work_sequence'"
              v-model="receiptInputs[row.id]"
              class="receipt-input"
              :data-testid="`receipt-input-${row.id}`"
              placeholder="开工回执号（可留空自动匹配）"
            />
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="onRowAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showBatchCheckIn" class="modal-backdrop" data-testid="batch-checkin-modal">
      <form class="modal modal-wide" @submit.prevent="submitBatchCheckIn">
        <h3>批量确认班组到岗</h3>
        <p class="modal-tip">一次提交挂瓦组实际到岗人员；仅当天当班次已分配记录生效，同名工匠请填写分配记录 ID。</p>
        <div class="form-grid">
          <label class="create-field">
            <span>班组编号/名称</span>
            <input v-model="batchForm.team" data-testid="batch-team" placeholder="如：挂瓦组" />
          </label>
          <label class="create-field">
            <span>日期</span>
            <input v-model="batchForm.date" data-testid="batch-date" type="date" />
          </label>
          <label class="create-field">
            <span>班次</span>
            <select v-model="batchForm.shift" data-testid="batch-shift">
              <option value="白班">白班</option>
              <option value="夜班">夜班</option>
              <option value="早班">早班</option>
              <option value="中班">中班</option>
            </select>
          </label>
          <label class="create-field">
            <span>分配工序</span>
            <input v-model="batchForm.process" data-testid="batch-process" placeholder="如：北屋面瓦作" />
          </label>
          <label class="create-field">
            <span>施工区域/作业面</span>
            <input v-model="batchForm.area" data-testid="batch-area" placeholder="如：北屋面" />
          </label>
          <label class="create-field">
            <span>幂等单号（重复提交保持一致）</span>
            <input v-model="batchForm.idempotency_key" data-testid="batch-idempotency-key" placeholder="可留空，由名单和班次生成" />
          </label>
        </div>
        <label class="create-field">
          <span>分配记录 ID（逗号、空格或换行分隔；最可靠，可辨认同名工匠）</span>
          <textarea v-model="batchForm.assignment_ids_text" data-testid="batch-assignment-ids" rows="2" placeholder="如：12, 15"></textarea>
        </label>
        <label class="create-field">
          <span>到岗工匠姓名（逗号或换行分隔）</span>
          <textarea v-model="batchForm.names_text" data-testid="batch-names" rows="2" placeholder="如：甲, 齐运"></textarea>
        </label>

        <div v-if="selectableAssignments.length" class="assignment-picker" data-testid="batch-assignment-picker">
          <p>也可以直接勾选当前列表中的分配记录：</p>
          <label v-for="item in selectableAssignments" :key="item.id" class="assignment-option">
            <input type="checkbox" :value="Number(item.id)" v-model="selectedAssignmentIds" :data-testid="`batch-pick-${item.id}`" />
            <span>#{{ item.id }} {{ item.工匠姓名 }}｜{{ item.技艺类别 }}｜{{ item.分配工序 }}｜{{ item.班次 || '未填班次' }}</span>
          </label>
        </div>

        <div v-if="batchResult" class="batch-result" :data-ok="String(Boolean(batchResult.ok))" data-testid="batch-checkin-result">
          <strong data-testid="batch-result-message">{{ batchResult.message }}</strong>
          <p v-if="batchResult.receipt_no">回执编号：<span data-testid="batch-receipt-no">{{ batchResult.receipt_no }}</span></p>
          <p v-if="batchResult.can_start === false" class="error-text" data-testid="batch-missing-reason">
            {{ batchResult.missing_reason || '挂瓦工和起运工匠均到岗后才可开工' }}
          </p>
          <ul v-if="batchResult.invalid_items?.length" class="invalid-list" data-testid="batch-invalid-items">
            <li v-for="(item, index) in batchResult.invalid_items" :key="`${item.assignment_id ?? 'x'}-${index}`" :data-assignment-id="item.assignment_id">
              {{ item.reason }}
            </li>
          </ul>
        </div>

        <div class="page-actions">
          <button class="btn" type="button" @click="showBatchCheckIn = false">关闭</button>
          <button class="btn primary" data-testid="batch-checkin-submit" type="submit" :disabled="batchSubmitting">
            {{ batchSubmitting ? '提交中…' : '确认批量签到' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showTransfer" class="modal-backdrop" data-testid="transfer-modal">
      <form class="modal" @submit.prevent="submitTransfer">
        <h3>工匠调班：#{{ transferRow?.id }} {{ transferRow?.工匠姓名 }}</h3>
        <p class="modal-tip">并发签到与调班以实际受理回执为准；已凭回执开工的班次要领开工，迟到调班不会改写旧班次。</p>
        <label class="create-field">
          <span>调入工序</span>
          <input v-model="transferForm.target_process" data-testid="transfer-target-process" placeholder="如：南屋面瓦作" required />
        </label>
        <label class="create-field">
          <span>调入作业面</span>
          <input v-model="transferForm.target_area" data-testid="transfer-target-area" placeholder="如：南屋面" />
        </label>
        <label class="create-field">
          <span>调入班次</span>
          <select v-model="transferForm.target_shift" data-testid="transfer-target-shift">
            <option value="">保持原班次</option>
            <option value="白班">白班</option>
            <option value="夜班">夜班</option>
            <option value="早班">早班</option>
            <option value="中班">中班</option>
          </select>
        </label>
        <label class="create-field">
          <span>原因</span>
          <input v-model="transferForm.reason" data-testid="transfer-reason" placeholder="如：南屋面起运支援" />
        </label>
        <p v-if="transferMessage" :class="transferOk ? 'success-text' : 'error-text'" data-testid="transfer-message">{{ transferMessage }}</p>
        <div class="page-actions">
          <button class="btn" type="button" @click="showTransfer = false">取消</button>
          <button class="btn primary" data-testid="transfer-submit" type="submit" :disabled="transferSubmitting">确认调班</button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  batchCheckIn,
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
  transferAssignment,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

const receiptInputs = ref<Record<number, string>>({})
const showBatchCheckIn = ref(false)
const batchSubmitting = ref(false)
const selectedAssignmentIds = ref<number[]>([])
const batchResult = ref<Record<string, any> | null>(null)
const batchForm = ref<Record<string, string>>({
  team: '挂瓦组',
  date: new Date().toISOString().slice(0, 10),
  shift: '白班',
  process: '',
  area: '',
  idempotency_key: '',
  assignment_ids_text: '',
  names_text: '',
})

const showTransfer = ref(false)
const transferSubmitting = ref(false)
const transferRow = ref<EntryRow | null>(null)
const transferMessage = ref('')
const transferOk = ref(false)
const transferForm = ref<Record<string, string>>({
  target_process: '',
  target_area: '',
  target_shift: '',
  reason: '',
})

const selectableAssignments = computed(() =>
  meta.key === 'craftsman_assign'
    ? rows.value.filter((row) => ['已分配', '已到岗'].includes(String(row.status)))
    : [],
)

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((r) => r.status === meta.statuses[1]).length },
  { label: meta.metrics[2], value: rows.value.filter((r) => r.status === meta.statuses[meta.statuses.length - 1]).length },
])

const statusSummary = computed(() =>
  meta.statuses.map((s) => ({ status: s, count: rows.value.filter((r) => String(r.status) === s).length })),
)

function resetFilters() { filters.value = {}; void reload() }

async function exportRows() {
  errorMessage.value = ''
  try { await downloadEntries(meta.key, filters.value) }
  catch (e) { errorMessage.value = e instanceof Error ? e.message : '导出失败' }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((f) => [f, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true; errorMessage.value = ''
  try {
    const r = await createEntry(meta.key, createValues.value)
    if (!r.ok) throw new Error(r.message)
    showCreate.value = false; await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '登记失败' }
  finally { creating.value = false }
}

function openBatchCheckIn() {
  errorMessage.value = ''
  batchResult.value = null
  selectedAssignmentIds.value = []
  batchForm.value = {
    team: '挂瓦组',
    date: new Date().toISOString().slice(0, 10),
    shift: '白班',
    process: '',
    area: '',
    idempotency_key: `ui-${Date.now()}`,
    assignment_ids_text: '',
    names_text: '',
  }
  showBatchCheckIn.value = true
}

function splitList(text: string): string[] {
  return text.split(/[,，;；\n\r、\s]+/).map((item) => item.trim()).filter(Boolean)
}

async function submitBatchCheckIn() {
  batchSubmitting.value = true
  errorMessage.value = ''
  try {
    const textIds = splitList(batchForm.value.assignment_ids_text).map(Number).filter((n) => Number.isInteger(n))
    const assignmentIds = Array.from(new Set([...selectedAssignmentIds.value, ...textIds]))
    const names = splitList(batchForm.value.names_text)
    const payload: Record<string, unknown> = {
      team: batchForm.value.team,
      date: batchForm.value.date,
      shift: batchForm.value.shift,
      process: batchForm.value.process,
      area: batchForm.value.area,
      idempotency_key: batchForm.value.idempotency_key || undefined,
    }
    if (assignmentIds.length) payload.assignment_ids = assignmentIds
    if (names.length) payload.names = names
    const result = await batchCheckIn(payload)
    batchResult.value = result
    if (!result.ok && result.can_start !== true) {
      errorMessage.value = result.message || '签到未满足开工条件'
    }
    await reload()
  } catch (e) {
    errorMessage.value = e instanceof Error ? e.message : '批量签到失败'
  } finally {
    batchSubmitting.value = false
  }
}

function openTransfer(row: EntryRow) {
  transferRow.value = row
  transferMessage.value = ''
  transferOk.value = false
  transferForm.value = {
    target_process: String(row.分配工序 ?? ''),
    target_area: String(row.施工区域 ?? ''),
    target_shift: '',
    reason: '',
  }
  showTransfer.value = true
}

async function submitTransfer() {
  if (!transferRow.value) return
  transferSubmitting.value = true
  transferMessage.value = ''
  try {
    const result = await transferAssignment(Number(transferRow.value.id), { ...transferForm.value })
    transferOk.value = Boolean(result.ok)
    transferMessage.value = result.message
    if (!result.ok) throw new Error(result.message)
    showTransfer.value = false
    await reload()
  } catch (e) {
    transferOk.value = false
    transferMessage.value = e instanceof Error ? e.message : '调班失败'
  } finally {
    transferSubmitting.value = false
  }
}

function onRowAction(action: string, row: EntryRow) {
  if (meta.key === 'craftsman_assign' && action === '调班') {
    openTransfer(row)
    return
  }
  void runAction(action, row)
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const context: Record<string, unknown> = {}
    if (meta.key === 'work_sequence' && action === '开始施工') {
      const receiptId = receiptInputs.value[Number(row.id)]?.trim()
      if (receiptId) context.receipt_id = receiptId
    }
    const r = await applyAction(meta.key, Number(row.id), action, context)
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '操作失败' }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items; total.value = payload.total
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '业务列表读取失败' }
}

onMounted(reload)
</script>

<style scoped>
.modal-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.35); display:flex; align-items:center; justify-content:center; z-index:100; }
.modal { background:#fff; border-radius:8px; padding:24px; width:480px; max-height:80vh; overflow-y:auto; }
.modal-wide { width:760px; }
.modal-tip { margin: 0 0 14px; color: var(--text-secondary,#4a5568); font-size: 13px; line-height: 1.6; }
.form-grid { display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 12px; }
.create-field { display:flex; flex-direction:column; gap:4px; margin-bottom:12px; }
.create-field span { font-size:13px; color:var(--text-secondary,#4a5568); }
.create-field input, .create-field select, .create-field textarea { padding:6px 8px; border:1px solid var(--border-color,#e2e8f0); border-radius:4px; font-size:13px; }
.receipt-input { width: 190px; margin-bottom: 4px; padding: 4px 6px; border: 1px solid var(--border-color,#e2e8f0); border-radius: 4px; font-size: 12px; }
.assignment-picker { border:1px solid var(--border-color,#e2e8f0); border-radius:6px; padding:10px; margin-bottom:12px; max-height:160px; overflow:auto; }
.assignment-picker p { margin:0 0 8px; font-size:13px; }
.assignment-option { display:flex; gap:8px; align-items:flex-start; font-size:12px; line-height:1.5; margin-bottom:4px; }
.batch-result { border:1px solid #cbd5e0; background:#f7fafc; border-radius:6px; padding:10px 12px; margin-bottom:12px; font-size:13px; }
.batch-result[data-ok="false"] { border-color:#feb2b2; background:#fff5f5; }
.invalid-list { margin:8px 0 0; padding-left:18px; color:#c53030; }
.success-text { color:#2f855a; }
@media (max-width: 720px) { .form-grid { grid-template-columns: 1fr; } .modal-wide { width: calc(100vw - 32px); } }
</style>