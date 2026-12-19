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
const tocModeLabel = computed(() => ({ word_field: t('semanticImport.tocModeWordField'), static_non_field: t('semanticImport.tocModeStaticNonField'), none: t('semanticImport.tocModeNone') }[tocModeValue.value] || ''))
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
</style>
