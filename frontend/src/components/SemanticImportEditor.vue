<template>
  <section class="semantic-import-editor" data-test="semantic-import-editor">
    <div class="compiler-status" :class="compilerMode" data-test="compiler-mode-badge">
      <span class="badge" :class="compilerMode === 'llm' ? 'badge-llm' : 'badge-fallback'">
        {{ compilerMode === 'llm' ? t('semanticImport.modeLlm') : t('semanticImport.modeFallback') }}
      </span>
      <p v-if="compilerMode === 'deterministic_fallback'" class="fallback-explanation">{{ fallbackExplanation }}</p>
      <p v-if="attempts > 1" class="attempts-note">{{ t('semanticImport.attempts', { count: attempts }) }}</p>
    </div>

    <section v-if="conflicts.length" class="conflicts-section" data-test="semantic-conflicts">
      <h4>{{ t('semanticImport.conflictsTitle') }} ({{ conflicts.length }})</h4>
      <article v-for="conflict in conflicts" :key="conflict.code + conflict.title" class="conflict-card" :data-test="'conflict-card-' + conflict.code">
        <strong>{{ conflict.title }}</strong>
        <p>{{ conflict.description }}</p>
        <p v-if="conflict.suggested_resolution" class="suggestion">{{ t('semanticImport.suggestedResolution') }}: {{ conflict.suggested_resolution }}</p>
        <div v-if="conflict.spec_evidence || conflict.master_evidence" class="spec-master-compare" data-test="spec-master-compare">
          <div class="evidence-col" data-test="spec-evidence-col"><span class="evidence-label">{{ t('semanticImport.specEvidenceLabel') }}</span><p>{{ conflict.spec_evidence || t('semanticImport.evidenceNone') }}</p></div>
          <div class="evidence-col" data-test="master-evidence-col"><span class="evidence-label">{{ t('semanticImport.masterEvidenceLabel') }}</span><p>{{ conflict.master_evidence || t('semanticImport.evidenceNone') }}</p></div>
          <div class="conflict-resolution" :data-test="'conflict-resolution-' + conflict.code">
            <label class="policy-choice"><input type="radio" :name="'resolve-' + conflict.code" value="use_spec" :checked="resolvedConflictsLocal[conflict.code] === 'use_spec'" :disabled="busy" @change="setResolution(conflict.code, 'use_spec')" />{{ t('semanticImport.resolutionUseSpec') }}</label>
            <label class="policy-choice"><input type="radio" :name="'resolve-' + conflict.code" value="use_master" :checked="resolvedConflictsLocal[conflict.code] === 'use_master'" :disabled="busy" @change="setResolution(conflict.code, 'use_master')" />{{ t('semanticImport.resolutionUseMaster') }}</label>
            <label class="policy-choice"><input type="radio" :name="'resolve-' + conflict.code" value="acknowledge" :checked="resolvedConflictsLocal[conflict.code] === 'acknowledge'" :disabled="busy" @change="setResolution(conflict.code, 'acknowledge')" />{{ t('semanticImport.resolutionAcknowledge') }}</label>
          </div>
        </div>
      </article>
    </section>

    <section v-if="gaps.length" class="gaps-section" data-test="semantic-gaps">
      <h4>{{ t('semanticImport.gapsTitle') }} ({{ gaps.length }})</h4>
      <article v-for="gap in gaps" :key="gap.code + gap.title" class="gap-card" :class="{ blocking: gap.blocking }">
        <strong>{{ gap.title }}</strong>
        <span v-if="gap.blocking" class="blocking-tag">{{ t('semanticImport.blocking') }}</span>
        <p>{{ gap.description }}</p>
      </article>
    </section>

    <section v-if="captionPolicyLocal" class="caption-policy-section" data-test="caption-policy-selector">
      <h4>{{ t('semanticImport.captionPolicyTitle') }}</h4>
      <label class="rule-choice">{{ t('semanticImport.figurePatternLabel') }}
        <select v-model="captionPolicyLocal.figure_pattern" :disabled="busy" data-test="figure-pattern-select">
          <option v-for="opt in FIGURE_PATTERNS" :key="opt" :value="opt">{{ opt }}</option>
        </select>
      </label>
      <label class="rule-choice">{{ t('semanticImport.tablePatternLabel') }}
        <select v-model="captionPolicyLocal.table_pattern" :disabled="busy" data-test="table-pattern-select">
          <option v-for="opt in TABLE_PATTERNS" :key="opt" :value="opt">{{ opt }}</option>
        </select>
      </label>
      <label class="rule-choice">{{ t('semanticImport.separatorLabel') }}
        <select v-model="captionPolicyLocal.separator" :disabled="busy" data-test="caption-separator-select">
          <option value="space">{{ t('semanticImport.separatorSpace') }}</option>
          <option value="one_character">{{ t('semanticImport.separatorOneCharacter') }}</option>
          <option value="none">{{ t('semanticImport.separatorNone') }}</option>
        </select>
      </label>
    </section>

    <section v-if="tocModeValue" class="toc-mode-section" data-test="toc-mode-badge">
      <h4>{{ t('semanticImport.tocModeTitle') }}</h4>
      <span class="badge" data-test="toc-mode-value">{{ tocModeLabel }}</span>
      <template v-if="secondaryTocLists.length">
        <p>{{ t('semanticImport.secondaryTocListsTitle') }}</p>
        <ul data-test="secondary-toc-lists"><li v-for="(item, idx) in secondaryTocLists" :key="idx">{{ item.heading }}</li></ul>
      </template>
    </section>

    <section v-if="localIr" class="chapter-policy-section" data-test="chapter-policy-selector">
      <h4>{{ t('semanticImport.chapterPolicyTitle') }}</h4>
      <label class="policy-choice">
        <input type="radio" value="dynamic_archetype" v-model="chapterModeLocal" :disabled="busy" />
        {{ t('semanticImport.chapterPolicyDynamic') }}
      </label>
      <label class="policy-choice">
        <input type="radio" value="fixed" v-model="chapterModeLocal" :disabled="busy" />
        {{ t('semanticImport.chapterPolicyFixed') }}
      </label>
    </section>

    <section v-if="localIr" class="cover-slots-section" data-test="cover-slots-editor">
      <h4>{{ t('semanticImport.coverSlotsTitle') }} ({{ localIr.cover_slots.length }})</h4>
      <div v-for="(slot, index) in localIr.cover_slots" :key="index" class="cover-slot-row" data-test="cover-slot-row">
        <input v-model.trim="slot.label" :placeholder="t('semanticImport.slotLabel')" :disabled="busy" />
        <label class="ack"><input type="checkbox" v-model="slot.required" :disabled="busy" />{{ t('semanticImport.slotRequired') }}</label>
        <select v-model="slot.fill_mode" :disabled="busy">
          <option value="cell_replace">{{ t('semanticImport.fillModeCellReplace') }}</option>
          <option value="after_colon">{{ t('semanticImport.fillModeAfterColon') }}</option>
          <option value="underline_replace">{{ t('semanticImport.fillModeUnderlineReplace') }}</option>
          <option value="inline_split">{{ t('semanticImport.fillModeInlineSplit') }}</option>
        </select>
        <select v-model="slot.target_node_id" :disabled="busy" data-test="cover-slot-target">
          <option value="">{{ t('semanticImport.selectNode') }}</option>
          <option v-for="node in factNodes" :key="node.node_id" :value="node.node_id">{{ nodeLabel(node) }}</option>
        </select>
        <button type="button" class="small" data-test="remove-cover-slot" :disabled="busy" @click="removeCoverSlot(index)">{{ t('common.remove') }}</button>
      </div>
      <button type="button" class="small" data-test="add-cover-slot" :disabled="busy" @click="addCoverSlot">{{ t('semanticImport.addSlot') }}</button>
    </section>

    <section v-if="localIr && allRemovals.length" class="instruction-removals-section" data-test="instruction-removals">
      <h4>{{ t('semanticImport.removalsTitle') }} ({{ allRemovals.length }})</h4>
      <label v-for="removal in allRemovals" :key="removal.node_id" class="ack removal-row">
        <input type="checkbox" :checked="removalIncluded(removal.node_id)" :disabled="busy" @change="toggleRemoval(removal.node_id, $event.target.checked)" />
        <span>{{ removal.reason }}<small>{{ nodePreview(removal.node_id) }}</small></span>
      </label>
    </section>

    <section v-if="sandboxReport" class="sandbox-audit-section" data-test="sandbox-audit-panel">
      <h4>{{ t('semanticImport.sandbox.title') }}</h4>
      <div class="sandbox-badges">
        <span class="badge" :class="repairStatusClass" data-test="sandbox-repair-status">{{ repairStatusLabel }}</span>
        <span class="badge badge-neutral" data-test="sandbox-rounds-badge">{{ t('semanticImport.sandbox.roundsLabel', { executed: sandboxReport.rounds_executed ?? 0, max: sandboxReport.max_rounds ?? 2 }) }}</span>
        <span class="badge" :class="layoutBadgeClass" data-test="sandbox-layout-badge">{{ layoutBadgeLabel }}</span>
      </div>
      <p v-if="sandboxReport.layout_verification === 'skipped_no_runner'" class="layout-honesty-note" data-test="sandbox-layout-honesty-note">{{ t('semanticImport.sandbox.layoutHonestyNote') }}</p>

      <div v-if="sandboxScenarios.length" class="sandbox-scenarios" data-test="sandbox-scenarios">
        <article v-for="sc in sandboxScenarios" :key="sc.scenario" class="scenario-card" :class="sc.status" :data-test="'sandbox-scenario-' + sc.scenario">
          <div class="scenario-head">
            <strong>{{ scenarioLabel(sc.scenario) }}</strong>
            <span class="scenario-status-dot" :class="sc.status">{{ sc.status }}</span>
          </div>
          <div class="scenario-metrics">
            <span>{{ t('semanticImport.sandbox.passedCount', { count: sc.passed_count ?? 0 }) }}</span>
            <span>{{ t('semanticImport.sandbox.blockingCount', { count: (sc.blocking_failures || []).length }) }}</span>
            <span>{{ t('semanticImport.sandbox.layoutNoticesCount', { count: (sc.layout_notices || []).length }) }}</span>
          </div>
          <ul v-if="(sc.blocking_failures || []).length" class="scenario-failures">
            <li v-for="(fail, idx) in sc.blocking_failures" :key="fail.code + ':' + idx">
              <code>{{ fail.code }}</code><span v-if="fail.object"> · {{ fail.object }}</span>
            </li>
          </ul>
        </article>
      </div>

      <div v-if="sandboxRounds.length" class="sandbox-rounds" data-test="sandbox-repair-rounds">
        <h5>{{ t('semanticImport.sandbox.auditTitle') }}</h5>
        <article v-for="round in sandboxRounds" :key="round.round_index" class="round-card" :class="round.status" :data-test="'sandbox-round-' + round.round_index">
          <div class="round-head">
            <strong>{{ t('semanticImport.sandbox.roundLabel', { round: round.round_index }) }}</strong>
            <span class="badge badge-neutral">{{ roundSourceLabel(round.source) }}</span>
            <span class="badge" :class="round.status === 'applied' ? 'badge-llm' : (round.status === 'reverted' ? 'badge-error' : 'badge-neutral')">{{ roundStatusLabel(round.status) }}</span>
            <span class="round-delta">{{ t('semanticImport.sandbox.beforeAfter', { before: round.before_blocking_count ?? 0, after: round.after_blocking_count ?? 0 }) }}</span>
          </div>
          <p v-if="round.status === 'reverted' && round.revert_reason" class="revert-reason" data-test="sandbox-revert-reason">{{ t('semanticImport.sandbox.revertReason', { reason: round.revert_reason }) }}</p>
          <div v-if="(round.accepted_ops || []).length" class="round-ops">
            <span>{{ t('semanticImport.sandbox.acceptedOps', { count: round.accepted_ops.length }) }}</span>
            <ul>
              <li v-for="(op, idx) in round.accepted_ops" :key="idx"><code>{{ op.op }}</code><span v-if="op.reason"> · {{ op.reason }}</span></li>
            </ul>
          </div>
          <div v-if="(round.rejected_ops || []).length" class="round-ops rejected">
            <span>{{ t('semanticImport.sandbox.rejectedOps', { count: round.rejected_ops.length }) }}</span>
            <ul>
              <li v-for="(op, idx) in round.rejected_ops" :key="idx"><code>{{ op.op }}</code> · {{ op.reason }}</li>
            </ul>
          </div>
        </article>
      </div>

      <div v-if="visualAssistSummary" class="visual-assist-box" data-test="sandbox-visual-assist">
        <strong>{{ t('semanticImport.sandbox.visualAssistTitle') }}:</strong>
        <span>{{ visualAssistSummary }}</span>
      </div>

      <div v-if="sandboxGapEntries.length" class="sandbox-gaps" data-test="sandbox-gap-entries">
        <h5>{{ t('semanticImport.sandbox.gapsTitle') }} ({{ sandboxGapEntries.length }})</h5>
        <ul>
          <li v-for="(entry, idx) in sandboxGapEntries" :key="entry.gap_code + ':' + idx" class="sandbox-gap-item">
            <span class="gap-sev-pill" :class="'sev-' + entry.severity">{{ entry.severity }}</span>
            <code>{{ entry.gap_code }}</code>
            <span>{{ entry.remediation_hint }}</span>
          </li>
        </ul>
      </div>
    </section>

    <section v-if="showTeacherConfirmBanner" class="teacher-confirm-banner" data-test="teacher-confirmation-advisory" role="status">
      <strong>{{ t('semanticImport.sandbox.teacherConfirmTitle') }}</strong>
      <p>{{ t('semanticImport.sandbox.teacherConfirmBody') }}</p>
      <ul v-if="effectiveRecommendedPlaceholderIds.length">
        <li v-for="id in effectiveRecommendedPlaceholderIds" :key="id"><code>{{ id }}</code></li>
      </ul>
    </section>

    <section v-if="placeholderCandidates.length" class="sample-placeholders-section" data-test="sample-placeholders">
      <h4>{{ t('semanticImport.placeholdersTitle') }} ({{ placeholderCandidates.length }})</h4>
      <p class="placeholders-note">{{ t('semanticImport.placeholdersNote') }}</p>
      <label v-for="item in placeholderCandidates" :key="item.node_id" class="ack placeholder-row">
        <input type="checkbox" :checked="confirmedPlaceholderIds.includes(item.node_id)" :disabled="busy" @change="togglePlaceholder(item.node_id, $event.target.checked)" />
        <span>{{ placeholderKindLabel(item.kind) }} · {{ item.preview }}</span>
      </label>
    </section>
  </section>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from '../i18n'

const props = defineProps({
  candidate: { type: Object, required: true },
  chapterPolicyMode: { type: String, default: null },
  confirmedSamplePlaceholderIds: { type: Array, default: () => [] },
  semanticIr: { type: Object, default: null },
  busy: { type: Boolean, default: false },
  resolvedConflicts: { type: Object, default: () => ({}) },
  captionPolicy: { type: Object, default: null },
  sandboxReport: { type: Object, default: null },
  gapEntries: { type: Array, default: () => [] },
  pageVisualAssist: { type: Object, default: null },
  recommendedSamplePlaceholderIds: { type: Array, default: () => [] },
  requiresTeacherConfirmation: { type: Boolean, default: false },
})
const emit = defineEmits(['update:chapterPolicyMode', 'update:confirmedSamplePlaceholderIds', 'update:semanticIr', 'update:resolvedConflicts', 'update:captionPolicy'])
const { t } = useI18n()

const extensions = computed(() => props.candidate?.definition?.extensions || {})
const baseIr = computed(() => extensions.value.semantic_ir || null)
const factNodes = computed(() => extensions.value.fact_nodes_summary || [])
const compilerMode = computed(() => extensions.value.compiler_mode)
const attempts = computed(() => extensions.value.attempts || 0)
const conflicts = computed(() => extensions.value.conflicts_for_teacher || [])
const gaps = computed(() => extensions.value.unsupported_gaps || [])
const placeholderCandidates = computed(() => props.candidate?.admission_assessment?.sample_placeholder_candidates || [])
const sandboxScenarios = computed(() => props.sandboxReport?.final_scenarios || props.sandboxReport?.initial_scenarios || [])
const sandboxRounds = computed(() => props.sandboxReport?.rounds || [])
const sandboxGapEntries = computed(() => (Array.isArray(props.gapEntries) && props.gapEntries.length ? props.gapEntries : []))
const effectiveRecommendedPlaceholderIds = computed(() => {
  if (props.recommendedSamplePlaceholderIds?.length) return props.recommendedSamplePlaceholderIds
  return props.sandboxReport?.recommended_sample_placeholder_ids || []
})
const showTeacherConfirmBanner = computed(() => Boolean(
  props.requiresTeacherConfirmation
  || props.sandboxReport?.requires_teacher_confirmation
  || effectiveRecommendedPlaceholderIds.value.length,
))
const repairStatusLabel = computed(() => ({
  clean_initial: t('semanticImport.sandbox.statusClean'),
  repaired: t('semanticImport.sandbox.statusRepaired'),
  partial_repair: t('semanticImport.sandbox.statusPartial'),
  unrepaired: t('semanticImport.sandbox.statusUnrepaired'),
}[props.sandboxReport?.repair_status] || props.sandboxReport?.repair_status || ''))
const repairStatusClass = computed(() => {
  const st = props.sandboxReport?.repair_status
  if (st === 'clean_initial' || st === 'repaired') return 'badge-llm'
  if (st === 'partial_repair') return 'badge-fallback'
  return 'badge-error'
})
const layoutBadgeLabel = computed(() => ({
  verified: t('semanticImport.sandbox.layoutVerified'),
  skipped_no_runner: t('semanticImport.sandbox.layoutSkipped'),
  failed: t('semanticImport.sandbox.layoutFailed'),
}[props.sandboxReport?.layout_verification] || t('semanticImport.sandbox.layoutSkipped')))
const layoutBadgeClass = computed(() => {
  const st = props.sandboxReport?.layout_verification
  if (st === 'verified') return 'badge-llm'
  if (st === 'failed') return 'badge-error'
  return 'badge-fallback'
})
const visualAssistSummary = computed(() => {
  const va = props.pageVisualAssist
  if (!va) return ''
  if (!va.enabled || va.status === 'disabled') return ''
  if (va.status === 'ok') return t('semanticImport.sandbox.visualAssistPages', { pages: va.pages_inspected ?? 0, hints: (va.hints || []).length })
  return t('semanticImport.sandbox.visualAssistUnavailable', { status: va.status })
})
function scenarioLabel(name) {
  return ({
    normal: t('semanticImport.sandbox.scenarioNormal'),
    stress: t('semanticImport.sandbox.scenarioStress'),
    dynamic_edit: t('semanticImport.sandbox.scenarioDynamic'),
  }[name] || name)
}
function roundSourceLabel(src) {
  return ({
    deterministic: t('semanticImport.sandbox.sourceDeterministic'),
    llm: t('semanticImport.sandbox.sourceLlm'),
    combined: t('semanticImport.sandbox.sourceCombined'),
  }[src] || src)
}
function roundStatusLabel(st) {
  return ({
    applied: t('semanticImport.sandbox.roundApplied'),
    reverted: t('semanticImport.sandbox.roundReverted'),
    no_ops: t('semanticImport.sandbox.roundNoOps'),
  }[st] || st)
}

const FIGURE_PATTERNS = ['图 {chapter}.{index}', '图 {chapter}-{index}', '图 {index}', 'Figure {chapter}.{index}', 'Figure {chapter}-{index}', 'Figure {index}']
const TABLE_PATTERNS = ['表 {chapter}.{index}', '表 {chapter}-{index}', '表 {index}', 'Table {chapter}.{index}', 'Table {chapter}-{index}', 'Table {index}']
const SEPARATORS = ['space', 'one_character', 'none']
function defaultCaptionPolicy() { return { figure_pattern: '图 {chapter}.{index}', table_pattern: '表 {chapter}.{index}', separator: 'space' } }
function cloneCaptionPolicy(value) {
  const base = defaultCaptionPolicy()
  if (!value || !FIGURE_PATTERNS.includes(value.figure_pattern)) return base
  return {
    figure_pattern: value.figure_pattern,
    table_pattern: TABLE_PATTERNS.includes(value.table_pattern) ? value.table_pattern : base.table_pattern,
    separator: SEPARATORS.includes(value.separator) ? value.separator : base.separator,
  }
}
function sourceCaptionPolicy() { return props.captionPolicy || extensions.value.caption_policy || baseIr.value?.object_policies?.caption_policy }
const tocModeValue = computed(() => extensions.value.toc_mode || baseIr.value?.toc_and_page_policy?.toc_mode || null)
const tocModeLabel = computed(() => ({ word_field: t('semanticImport.tocModeWordField'), static_upgrade: t('semanticImport.tocModeStaticUpgrade'), none: t('semanticImport.tocModeNone') }[tocModeValue.value] || ''))
const secondaryTocLists = computed(() => extensions.value.secondary_toc_lists || [])

function cloneIr(value) { return value ? JSON.parse(JSON.stringify(value)) : null }

const localIr = ref(cloneIr(props.semanticIr || baseIr.value))
const allRemovals = ref(localIr.value?.instruction_removals ? cloneIr(localIr.value.instruction_removals) : [])
const excludedRemovalIds = ref(new Set())
const captionPolicyLocal = ref(cloneCaptionPolicy(sourceCaptionPolicy()))
const resolvedConflictsLocal = ref({ ...(props.resolvedConflicts || {}) })

function resetFromCandidate() {
  localIr.value = cloneIr(props.semanticIr || baseIr.value)
  allRemovals.value = localIr.value?.instruction_removals ? cloneIr(localIr.value.instruction_removals) : []
  excludedRemovalIds.value = new Set()
  captionPolicyLocal.value = cloneCaptionPolicy(sourceCaptionPolicy())
  resolvedConflictsLocal.value = { ...(props.resolvedConflicts || {}) }
}

watch(() => props.candidate, resetFromCandidate)

function emitIr() {
  if (!localIr.value) return
  const ir = { ...localIr.value, instruction_removals: allRemovals.value.filter((r) => !excludedRemovalIds.value.has(r.node_id)) }
  emit('update:semanticIr', ir)
}

watch(localIr, emitIr, { deep: true })
watch(captionPolicyLocal, (value) => emit('update:captionPolicy', { ...value }), { deep: true })
function setResolution(code, choice) {
  resolvedConflictsLocal.value = { ...resolvedConflictsLocal.value, [code]: choice }
  emit('update:resolvedConflicts', { ...resolvedConflictsLocal.value })
}

const chapterModeLocal = computed({
  get: () => props.chapterPolicyMode || localIr.value?.chapter_policy?.mode || 'dynamic_archetype',
  set: (value) => {
    if (localIr.value) localIr.value.chapter_policy.mode = value
    emit('update:chapterPolicyMode', value)
  },
})

function removalIncluded(nodeId) { return !excludedRemovalIds.value.has(nodeId) }
function toggleRemoval(nodeId, checked) {
  const next = new Set(excludedRemovalIds.value)
  if (checked) next.delete(nodeId)
  else next.add(nodeId)
  excludedRemovalIds.value = next
  emitIr()
}

const confirmedPlaceholderIds = computed(() => props.confirmedSamplePlaceholderIds || [])
function togglePlaceholder(nodeId, checked) {
  const current = new Set(confirmedPlaceholderIds.value)
  if (checked) current.add(nodeId)
  else current.delete(nodeId)
  emit('update:confirmedSamplePlaceholderIds', [...current])
}

function nodeLabel(node) {
  const location = node.paragraph_index != null ? `¶${node.paragraph_index}`
    : (node.table_index != null ? `#${node.table_index}.${node.row_index ?? ''}.${node.col_index ?? ''}` : '')
  return [location, node.text || ''].filter(Boolean).join(' · ') || node.node_id
}
function nodePreview(nodeId) {
  const node = factNodes.value.find((n) => n.node_id === nodeId)
  return node ? nodeLabel(node) : nodeId
}
function addCoverSlot() {
  if (!localIr.value) return
  const index = localIr.value.cover_slots.length + 1
  localIr.value.cover_slots.push({
    field_key: `custom_slot_${index}`,
    label: '',
    required: true,
    target_node_id: factNodes.value[0]?.node_id || '',
    fill_mode: 'after_colon',
    evidence: '',
  })
}
function removeCoverSlot(index) {
  if (!localIr.value) return
  localIr.value.cover_slots.splice(index, 1)
}
function placeholderKindLabel(kind) {
  return kind === 'equation_omml' ? t('semanticImport.kindEquation') : t('semanticImport.kindChart')
}
const fallbackExplanation = computed(() => {
  const reason = extensions.value.fallback_reason
  if (!reason) return t('semanticImport.fallbackGeneric')
  if (reason === 'ai_not_configured') return t('semanticImport.fallbackAiNotConfigured')
  if (reason.startsWith('grounding_failed_after_retry')) {
    return t('semanticImport.fallbackGroundingFailed', { detail: reason.replace('grounding_failed_after_retry: ', '') })
  }
  if (reason === 'unexpected_loop_exit') return t('semanticImport.fallbackUnexpected')
  return t('semanticImport.fallbackWithReason', { reason })
})

onMounted(() => {
  emitIr()
  emit('update:chapterPolicyMode', chapterModeLocal.value)
  emit('update:captionPolicy', { ...captionPolicyLocal.value })
  emit('update:resolvedConflicts', { ...resolvedConflictsLocal.value })
})
</script>

<style scoped>
.semantic-import-editor {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.compiler-status {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.badge {
  display: inline-block;
  width: fit-content;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}
.badge-llm {
  background: var(--success-container, #e3f3e5);
  color: var(--on-success-container, #1e6b2e);
}
.badge-fallback {
  background: var(--warning-container, #fdecc8);
  color: var(--on-warning-container, #7a5600);
}
.fallback-explanation,
.attempts-note {
  font-size: 12px;
  color: var(--on-surface-variant);
}
.conflict-card,
.gap-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  margin-top: 6px;
}
.gap-card.blocking {
  border-color: var(--error, #b3261e);
}
.blocking-tag {
  color: var(--error, #b3261e);
  font-size: 11px;
  font-weight: 600;
  margin-left: 6px;
}
.cover-slot-row,
.removal-row,
.placeholder-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 6px;
}
.policy-choice {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
}
.spec-master-compare {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-top: 8px;
}
.evidence-col {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 8px;
}
.evidence-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--on-surface-variant);
}
.conflict-resolution {
  grid-column: 1 / -1;
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
}
.caption-policy-section,
.toc-mode-section {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.sandbox-audit-section {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface-container-low, #f8fafc);
  display: grid;
  gap: 10px;
}
.sandbox-audit-section h4,
.sandbox-audit-section h5 {
  margin: 0;
}
.sandbox-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge-neutral {
  background: var(--surface-variant, #eef1f4);
  color: var(--on-surface-variant, #374151);
}
.badge-error {
  background: var(--error-container, #fee2e2);
  color: var(--error, #991b1b);
}
.layout-honesty-note {
  margin: 0;
  font-size: 12px;
  color: var(--on-surface-variant);
}
.sandbox-scenarios {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 8px;
}
.scenario-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  background: var(--surface, #fff);
  display: grid;
  gap: 4px;
  font-size: 12px;
}
.scenario-card.fail,
.scenario-card.error {
  border-color: var(--error, #b3261e);
}
.scenario-head,
.round-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.scenario-status-dot {
  margin-left: auto;
  font-size: 11px;
  font-weight: 600;
}
.scenario-status-dot.pass {
  color: #166534;
}
.scenario-status-dot.fail,
.scenario-status-dot.error {
  color: var(--error, #b3261e);
}
.scenario-metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  color: var(--on-surface-variant);
  font-size: 11px;
}
.scenario-failures,
.round-ops ul,
.sandbox-gaps ul,
.teacher-confirm-banner ul {
  margin: 4px 0 0;
  padding-left: 18px;
  font-size: 12px;
}
.sandbox-rounds {
  display: grid;
  gap: 8px;
}
.round-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  background: var(--surface, #fff);
  display: grid;
  gap: 4px;
  font-size: 12px;
}
.round-card.reverted {
  border-color: var(--error, #b3261e);
}
.round-delta {
  margin-left: auto;
  font-size: 11px;
  color: var(--on-surface-variant);
}
.revert-reason {
  margin: 0;
  font-size: 12px;
  color: var(--error, #991b1b);
}
.round-ops.rejected {
  color: var(--on-surface-variant);
}
.teacher-confirm-banner {
  border: 1px solid #d97706;
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--warning-container, #fef3c7);
  color: var(--on-warning-container, #78350f);
  font-size: 12px;
}
.teacher-confirm-banner p {
  margin: 4px 0 0;
}
.visual-assist-box {
  font-size: 12px;
  color: var(--on-surface-variant);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.sandbox-gap-item {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
}
.gap-sev-pill {
  font-size: 10px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
}
.gap-sev-pill.sev-blocker {
  background: var(--error-container, #fee2e2);
  color: var(--error, #991b1b);
}
.gap-sev-pill.sev-warning {
  background: var(--warning-container, #fef3c7);
  color: #92400e;
}
.gap-sev-pill.sev-info {
  background: var(--primary-fixed, #dbeafe);
  color: var(--primary, #1d4ed8);
}
</style>
