<template>
  <teleport to="body">
    <div v-if="show" class="modal-overlay" @click="close">
      <div class="modal-content" @click.stop>
        <div class="modal-header">
          <h3 class="modal-title">
            <Icon icon="mdi:file-import-outline" width="20" height="20" class="text-primary title-icon" />
            {{ t('annotationImport.title') }}
          </h3>
          <button class="btn btn-ghost" @click="close" aria-label="Close">
            <Icon icon="mdi:close" width="20" height="20" />
          </button>
        </div>

        <div class="modal-body">
          <p class="import-description">{{ t('annotationImport.description') }}</p>

          <div class="form-group">
            <label class="form-label" for="annotation-files">{{ t('annotationImport.files') }}</label>
            <input
              id="annotation-files"
              ref="fileInput"
              type="file"
              multiple
              accept=".json,.jsonl,.txt"
              class="form-control file-input"
              @change="onFilesPicked"
            />
            <p class="files-hint">{{ t('annotationImport.filesHint') }}</p>
            <ul v-if="pickedNames.length" class="file-list">
              <li v-for="name in pickedNames" :key="name">
                <Icon :icon="isSourceName(name) ? 'mdi:text-box-outline' : 'mdi:code-json'" width="14" height="14" />
                <span>{{ name }}</span>
              </li>
            </ul>
          </div>

          <div class="form-group">
            <label class="form-label" for="narrator-voice">{{ t('annotationImport.narratorVoice') }}</label>
            <input
              id="narrator-voice"
              v-model="narratorVoice"
              type="text"
              class="form-control voice-input"
              :placeholder="t('annotationImport.narratorVoiceHint')"
            />
          </div>
        </div>

        <div v-if="results.length" class="import-results">
          <div
            v-for="r in results"
            :key="r.name"
            class="result-row"
            :class="r.ok ? 'result-row--ok' : 'result-row--err'"
          >
            <Icon
              :icon="r.ok ? 'mdi:check-circle' : 'mdi:alert-circle'"
              width="16"
              height="16"
              class="result-icon"
            />
            <div class="result-text">
              <p class="result-title">{{ r.name }}</p>
              <p v-if="r.ok && r.summary" class="result-detail">{{ r.summary }}</p>
              <p v-if="r.ok && r.warnings?.length" class="result-detail result-warnings">
                {{ r.warnings.join(' · ') }}
              </p>
              <p v-if="!r.ok" class="result-detail">{{ r.error }}</p>
            </div>
          </div>
        </div>

        <div class="modal-footer">
          <button class="btn btn-outline" @click="close">{{ t('common.close') }}</button>
          <button
            class="btn btn-primary import-btn"
            :disabled="running || !annotationFiles.length"
            @click="startImport"
          >
            <Icon v-if="running" icon="mdi:loading" width="16" height="16" class="spinner" />
            <Icon v-else icon="mdi:upload" width="16" height="16" />
            {{ running ? t('annotationImport.importing') : t('annotationImport.start') }}
          </button>
        </div>
      </div>
    </div>
  </teleport>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Icon } from '@iconify/vue'
import { useI18n } from '../../i18n'
import { importAnnotations, type AnnotationImportResponse } from '../../api'

const props = defineProps<{
  show: boolean
  projectId: number
}>()

const emit = defineEmits<{
  close: []
  /** 全部文件处理完毕 (含失败); 父视图据此刷新管线状态 */
  imported: []
}>()

const { t } = useI18n()

const fileInput = ref<HTMLInputElement | null>(null)
/** 标注文件 (.json / .jsonl), 按文件名中的章号升序导入 */
const annotationFiles = ref<File[]>([])
/** 章节原文 .txt, 按文件名 stem 配对 (ch02.json ↔ ch02.txt) */
const sourceFiles = ref<Map<string, File>>(new Map())
const narratorVoice = ref('')
const running = ref(false)

interface ImportResult {
  name: string
  ok: boolean
  summary?: string
  warnings?: string[]
  error?: string
}
const results = ref<ImportResult[]>([])

const pickedNames = computed(() => [
  ...annotationFiles.value.map((f) => f.name),
  ...Array.from(sourceFiles.value.values(), (f) => f.name),
])

function isSourceName(name: string): boolean {
  return name.toLowerCase().endsWith('.txt')
}

/** 文件名 stem: 去扩展名 (ch02.json → ch02) */
function stem(name: string): string {
  return name.replace(/\.[^.]+$/, '')
}

/** 从文件名提取章号 (ch02 / ch_002 / chapter2 → 2); 提不出返回 null */
function chapterOf(name: string): number | null {
  const m = name.match(/(\d+)/)
  return m ? Number(m[1]) : null
}

function onFilesPicked(e: Event) {
  const input = e.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  const annotations = files.filter((f) => /\.(json|jsonl)$/i.test(f.name))
  const sources = files.filter((f) => /\.txt$/i.test(f.name))
  annotationFiles.value = annotations.sort((a, b) => (chapterOf(a.name) ?? 0) - (chapterOf(b.name) ?? 0))
  sourceFiles.value = new Map(sources.map((f) => [stem(f.name), f]))
}

function close() {
  emit('close')
}

function summarize(name: string, resp: AnnotationImportResponse): string {
  const parts = [
    `#${resp.chapter_index}`,
    `${resp.paragraphs_imported} ${t('annotationImport.paragraphs')}`,
    `${t('annotationImport.sourceMode')}: ${resp.source_mode}`,
  ]
  if (resp.source_paragraphs != null) parts.push(`${t('annotationImport.sourceParas')}: ${resp.source_paragraphs}`)
  if (resp.gap_positions) parts.push(`${t('annotationImport.gaps')}: ${resp.gap_positions}`)
  if (resp.dropped_titles.length) parts.push(`${t('annotationImport.dropped')}: ${resp.dropped_titles.join(' / ')}`)
  return `${name} → ${parts.join(' · ')}`
}

async function startImport() {
  running.value = true
  results.value = []
  let anyOk = false
  for (const file of annotationFiles.value) {
    const chapterIndex = chapterOf(file.name)
    const sourceText = sourceFiles.value.get(stem(file.name)) ?? null
    try {
      const resp = await importAnnotations(props.projectId, file, {
        ...(chapterIndex != null ? { chapterIndex } : {}),
        ...(narratorVoice.value.trim() ? { narratorVoice: narratorVoice.value.trim() } : {}),
        sourceText,
      })
      anyOk = true
      results.value.push({
        name: file.name,
        ok: true,
        summary: summarize(file.name, resp),
        warnings: resp.warnings,
      })
    } catch (e: any) {
      results.value.push({ name: file.name, ok: false, error: e?.message ?? String(e) })
    }
  }
  running.value = false
  if (anyOk) emit('imported')
}

// 重新打开时清空上一轮的选择与结果
watch(
  () => props.show,
  (show) => {
    if (show) {
      results.value = []
      annotationFiles.value = []
      sourceFiles.value = new Map()
      if (fileInput.value) fileInput.value.value = ''
    }
  },
)
</script>

<style scoped>
.modal-overlay {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  z-index: 1000;
  animation: fadeIn var(--transition) ease-out;
}
.modal-content {
  background: var(--color-card-bg);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-xl);
  width: 100%;
  max-width: 640px;
  max-height: 90vh;
  display: flex;
  flex-direction: column;
  animation: slideUp var(--transition) ease-out;
}
.modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--color-border);
}
.modal-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: var(--color-text);
  display: flex;
  align-items: center;
  gap: 8px;
}
.title-icon {
  color: var(--color-primary);
}
.modal-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px 20px;
}
.import-description {
  margin: 0 0 16px;
  font-size: 13px;
  color: var(--color-text-muted, var(--color-text-secondary));
  line-height: 1.5;
}
.form-group {
  margin-bottom: 14px;
}
.form-label {
  display: block;
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
  color: var(--color-text);
}
.file-input {
  width: 100%;
  padding: 8px;
  font-size: 13px;
}
.files-hint {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--color-text-muted, var(--color-text-secondary));
}
.file-list {
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
  font-size: 12px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.file-list li {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--color-text-secondary, var(--color-text));
}
.voice-input {
  width: 220px;
  max-width: 100%;
}
.import-results {
  padding: 0 20px 12px;
  max-height: 220px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.result-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 10px;
  border-radius: var(--radius);
  font-size: 12px;
}
.result-row--ok {
  background: var(--color-success-soft, rgba(5, 150, 105, 0.08));
  color: var(--color-success);
}
.result-row--err {
  background: var(--color-danger-soft, rgba(220, 38, 38, 0.08));
  color: var(--color-danger);
}
.result-icon {
  flex-shrink: 0;
  margin-top: 1px;
}
.result-text {
  min-width: 0;
  flex: 1;
}
.result-title {
  margin: 0;
  font-weight: 600;
  word-break: break-all;
}
.result-detail {
  margin: 2px 0 0;
  opacity: 0.9;
  word-break: break-all;
}
.result-warnings {
  opacity: 0.75;
}
.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
  padding: 16px 20px;
  border-top: 1px solid var(--color-border);
}
.import-btn {
  min-width: 120px;
}
@keyframes fadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}
@keyframes slideUp {
  from { opacity: 0; transform: translateY(10px); }
  to { opacity: 1; transform: translateY(0); }
}
@media (max-width: 767px) {
  .modal-content {
    margin: 12px;
    max-height: calc(100vh - 24px);
  }
  .voice-input {
    width: 100%;
  }
}
</style>
