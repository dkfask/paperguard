<template>
  <section class="gap-radar" data-test="template-gap-radar">
    <div class="radar-header">
      <div>
        <h2>{{ t('gapRadar.title') }}</h2>
        <p class="radar-desc">{{ t('gapRadar.description') }}</p>
      </div>
      <button type="button" class="small" data-test="gap-radar-refresh" :disabled="loading" @click="loadGaps">
        <span class="material-symbols-outlined" aria-hidden="true">refresh</span>
        {{ t('gapRadar.refresh') }}
      </button>
    </div>

    <div class="radar-filters" data-test="gap-radar-filters">
      <label class="radar-filter">
        <span>{{ t('gapRadar.filterSeverity') }}</span>
        <select v-model="severity" data-test="gap-radar-severity" :disabled="loading" @change="loadGaps">
          <option value="">{{ t('gapRadar.allSeverities') }}</option>
          <option value="blocker">{{ t('gapRadar.severityBlocker') }}</option>
          <option value="warning">{{ t('gapRadar.severityWarning') }}</option>
          <option value="info">{{ t('gapRadar.severityInfo') }}</option>
        </select>
      </label>
      <label class="radar-filter">
        <span>{{ t('gapRadar.filterCategory') }}</span>
        <select v-model="category" data-test="gap-radar-category" :disabled="loading" @change="loadGaps">
          <option value="">{{ t('gapRadar.allCategories') }}</option>
          <option v-for="cat in CATEGORIES" :key="cat" :value="cat">{{ categoryLabel(cat) }}</option>
        </select>
      </label>
      <label class="radar-filter">
        <span>{{ t('gapRadar.filterDays') }}</span>
        <select v-model.number="days" data-test="gap-radar-days" :disabled="loading" @change="loadGaps">
          <option :value="7">{{ t('gapRadar.daysOption', { days: 7 }) }}</option>
          <option :value="30">{{ t('gapRadar.daysOption', { days: 30 }) }}</option>
          <option :value="90">{{ t('gapRadar.daysOption', { days: 90 }) }}</option>
        </select>
      </label>
    </div>

    <div v-if="loading" class="radar-state" data-test="gap-radar-loading" role="status">{{ t('gapRadar.loading') }}</div>
    <div v-else-if="forbidden" class="radar-state radar-forbidden" data-test="gap-radar-forbidden" role="alert">
      <strong>{{ t('gapRadar.forbiddenTitle') }}</strong>
      <p>{{ t('gapRadar.forbiddenDetail') }}</p>
    </div>
    <div v-else-if="error" class="radar-state radar-error" data-test="gap-radar-error" role="alert">
      <strong>{{ t('gapRadar.errorTitle') }}</strong>
      <p>{{ error }}</p>
    </div>
    <template v-else>
      <div class="radar-kpis" data-test="gap-radar-kpis">
        <article class="kpi-card">
          <span class="kpi-label">{{ t('gapRadar.kpiImports') }}</span>
          <strong class="kpi-value">{{ summary.total_imports_analyzed }}</strong>
        </article>
        <article class="kpi-card">
          <span class="kpi-label">{{ t('gapRadar.kpiWithBlockers') }}</span>
          <strong class="kpi-value">{{ summary.imports_with_blockers }}</strong>
        </article>
        <article class="kpi-card">
          <span class="kpi-label">{{ t('gapRadar.kpiUniqueCodes') }}</span>
          <strong class="kpi-value">{{ summary.unique_gap_codes }}</strong>
        </article>
        <article class="kpi-card kpi-blocker">
          <span class="kpi-label">{{ t('gapRadar.kpiBlockerCodes') }}</span>
          <strong class="kpi-value">{{ summary.blocker_gap_codes }}</strong>
        </article>
      </div>

      <div v-if="items.length === 0" class="radar-state radar-empty" data-test="gap-radar-empty">
        <strong>{{ t('gapRadar.emptyTitle') }}</strong>
        <p>{{ t('gapRadar.emptyDetail') }}</p>
      </div>
      <div v-else class="radar-list" data-test="gap-radar-list">
        <article v-for="item in items" :key="item.gap_code" class="gap-item" :class="'sev-' + item.severity" :data-test="'gap-item-' + item.gap_code">
          <div class="gap-item-head">
            <span class="sev-pill" :class="'sev-' + item.severity">{{ severityLabel(item.severity) }}</span>
            <code class="gap-code">{{ item.gap_code }}</code>
            <span class="cat-tag">{{ categoryLabel(item.category) }}</span>
            <div class="gap-stats">
              <span>{{ t('gapRadar.affectedTemplates', { count: item.affected_templates }) }}</span>
              <span>{{ t('gapRadar.totalOccurrences', { count: item.total_occurrences }) }}</span>
            </div>
          </div>
          <p class="gap-hint">{{ item.remediation_hint }}</p>
          <div class="gap-meta">
            <span v-if="item.last_seen_at">{{ t('gapRadar.lastSeen', { date: shortDate(item.last_seen_at) }) }}</span>
            <div class="gap-sources">
              <span v-for="src in item.sources || []" :key="src" class="source-tag">{{ sourceLabel(src) }}</span>
            </div>
          </div>
        </article>
      </div>
    </template>
  </section>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { fetchTemplateCapabilityGaps } from '../api'
import { useI18n } from '../i18n'

const CATEGORIES = ['structure', 'toc', 'table', 'pagination', 'object', 'cover', 'caption', 'reference', 'layout', 'other']

const { t, formatDate } = useI18n()
const severity = ref('')
const category = ref('')
const days = ref(30)
const loading = ref(false)
const forbidden = ref(false)
const error = ref('')
const summary = ref({
  total_imports_analyzed: 0,
  imports_with_blockers: 0,
  total_gap_occurrences: 0,
  unique_gap_codes: 0,
  blocker_gap_codes: 0,
})
const items = ref([])

function severityLabel(value) {
  return ({
    blocker: t('gapRadar.severityBlocker'),
    warning: t('gapRadar.severityWarning'),
    info: t('gapRadar.severityInfo'),
  }[value] || value)
}

function categoryLabel(value) {
  const key = {
    structure: 'gapRadar.catStructure',
    toc: 'gapRadar.catToc',
    table: 'gapRadar.catTable',
    pagination: 'gapRadar.catPagination',
    object: 'gapRadar.catObject',
    cover: 'gapRadar.catCover',
    caption: 'gapRadar.catCaption',
    reference: 'gapRadar.catReference',
    layout: 'gapRadar.catLayout',
    other: 'gapRadar.catOther',
  }[value]
  return key ? t(key) : value
}

function sourceLabel(value) {
  const key = {
    fact_bundle: 'gapRadar.srcFactBundle',
    admission: 'gapRadar.srcAdmission',
    dual_source: 'gapRadar.srcDualSource',
    sandbox: 'gapRadar.srcSandbox',
    repair: 'gapRadar.srcRepair',
  }[value]
  return key ? t(key) : value
}

function shortDate(value) {
  if (!value) return '-'
  return formatDate ? formatDate(value, { year: 'numeric', month: '2-digit', day: '2-digit' }) : String(value).slice(0, 10)
}

async function loadGaps() {
  loading.value = true
  forbidden.value = false
  error.value = ''
  try {
    const data = await fetchTemplateCapabilityGaps({
      severity: severity.value || undefined,
      category: category.value || undefined,
      days: days.value,
      limit: 50,
    })
    summary.value = {
      total_imports_analyzed: data?.summary?.total_imports_analyzed ?? 0,
      imports_with_blockers: data?.summary?.imports_with_blockers ?? 0,
      total_gap_occurrences: data?.summary?.total_gap_occurrences ?? 0,
      unique_gap_codes: data?.summary?.unique_gap_codes ?? 0,
      blocker_gap_codes: data?.summary?.blocker_gap_codes ?? 0,
    }
    items.value = Array.isArray(data?.items) ? data.items : []
  } catch (err) {
    items.value = []
    if (err?.status === 403) {
      forbidden.value = true
    } else {
      error.value = err?.message || t('common.operationFailed')
    }
  } finally {
    loading.value = false
  }
}

onMounted(loadGaps)
</script>

<style scoped>
.gap-radar {
  display: grid;
  gap: 14px;
}
.radar-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  flex-wrap: wrap;
}
.radar-header h2 {
  margin: 0;
  font-size: 16px;
}
.radar-desc {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--on-surface-variant);
}
.radar-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  padding: 10px 0;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}
.radar-filter {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--on-surface-variant);
}
.radar-filter select {
  padding: 4px 8px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface, #fff);
  color: var(--on-surface, #1f2937);
  font-size: 12px;
}
.radar-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.kpi-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--surface-container-low, #f8fafc);
  display: grid;
  gap: 4px;
}
.kpi-card.kpi-blocker {
  border-color: var(--error, #b3261e);
}
.kpi-label {
  font-size: 11px;
  color: var(--on-surface-variant);
}
.kpi-value {
  font-size: 20px;
  line-height: 1.2;
}
.radar-state {
  border: 1px dashed var(--border);
  border-radius: 8px;
  padding: 16px;
  font-size: 13px;
  color: var(--on-surface-variant);
}
.radar-state p {
  margin: 6px 0 0;
}
.radar-forbidden,
.radar-error {
  border-style: solid;
  border-color: var(--error, #b3261e);
  background: var(--error-container, #fff1f0);
  color: var(--on-error-container, #7f1d1d);
}
.radar-list {
  display: grid;
  gap: 10px;
}
.gap-item {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface, #fff);
  display: grid;
  gap: 6px;
}
.gap-item.sev-blocker {
  border-left: 3px solid var(--error, #b3261e);
}
.gap-item.sev-warning {
  border-left: 3px solid #b45309;
}
.gap-item.sev-info {
  border-left: 3px solid var(--primary, #2563eb);
}
.gap-item-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.sev-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.sev-pill.sev-blocker {
  background: var(--error-container, #fee2e2);
  color: var(--error, #991b1b);
}
.sev-pill.sev-warning {
  background: var(--warning-container, #fef3c7);
  color: #92400e;
}
.sev-pill.sev-info {
  background: var(--primary-fixed, #dbeafe);
  color: var(--primary, #1d4ed8);
}
.gap-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.cat-tag,
.source-tag {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--border);
  color: var(--on-surface-variant);
}
.gap-stats {
  margin-left: auto;
  display: flex;
  gap: 10px;
  font-size: 11px;
  color: var(--on-surface-variant);
}
.gap-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--on-surface, #1f2937);
}
.gap-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 11px;
  color: var(--on-surface-variant);
}
.gap-sources {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
@media (max-width: 720px) {
  .radar-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .gap-stats {
    margin-left: 0;
    width: 100%;
  }
}
</style>
