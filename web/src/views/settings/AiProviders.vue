<template>
  <section class="providers">
    <div class="settings-section-head">
      <div>
        <div class="settings-section-title">供应商优先级</div>
        <p class="settings-section-desc">从上到下依次尝试已启用的模型。请求失败或需求书校验未通过时，同一份资料会发给下一家。</p>
      </div>
      <el-button type="primary" plain @click="edit(-1)"><Icon icon="ri:add-line" />添加供应商</el-button>
    </div>
    <div v-for="(p, i) in rows" :key="p.id" class="provider-row">
      <span class="rank" :class="{ first: p === active[0] }">{{ i + 1 }}</span>
      <div class="identity">
        <div class="line"><strong>{{ p.name }}</strong>
          <el-tag v-if="p === active[0]" size="small">首选</el-tag>
          <el-tag v-else-if="p === active.at(-1)" type="success" size="small">兜底</el-tag>
          <el-tag v-else-if="!p.enabled" type="info" size="small">已停用</el-tag>
        </div>
        <div class="meta">{{ p.protocol === 'openai' ? 'OpenAI' : 'Anthropic' }} · {{ p.model }}</div>
      </div>
      <div class="limits">{{ Math.min(p.timeout, budgetSeconds) }} 秒{{ p.timeout > budgetSeconds ? "（已封顶）" : "" }} · {{ p.max_tokens.toLocaleString() }} tokens</div>
      <div class="actions">
        <el-switch v-model="p.enabled" :aria-label="'启用 ' + p.name" :disabled="p.enabled && active.length === 1" />
        <el-button-group>
          <el-button :disabled="!i" title="上移" aria-label="上移" @click="move(i, -1)"><Icon icon="ri:arrow-up-line" /></el-button>
          <el-button :disabled="i === rows.length - 1" title="下移" aria-label="下移" @click="move(i, 1)"><Icon icon="ri:arrow-down-line" /></el-button>
        </el-button-group>
        <el-button link type="primary" @click="edit(i)">编辑</el-button>
        <el-popconfirm title="确认移除这家供应商？" @confirm="rows.splice(i, 1)">
          <template #reference>
            <el-button link type="danger" :disabled="p.enabled && active.length === 1">移除</el-button>
          </template>
        </el-popconfirm>
      </div>
    </div>
    <p class="settings-section-desc">
      每次生成最多等待 AI {{ budgetSeconds / 60 }} 分钟，重试、分段和备用模型共用这段时间。超时后保留原稿。
      <strong v-if="active.length > 1 && active.reduce((sum, p) => sum + p.timeout, 0) > budgetSeconds">按当前设置，排在后面的模型可能来不及调用。</strong>
    </p>
    <div v-if="active.length < 2" class="hint">
      <Icon icon="ri:information-line" />
      {{ active.length ? '当前只有一家启用，建议再添加一家作为兜底。' : '尚未设置模型。请先添加一家支持 OpenAI 或 Anthropic 协议的供应商。' }}
    </div>
    <el-dialog v-model="opened" :title="index < 0 ? '添加供应商' : '编辑供应商'" width="min(560px, 94vw)"
               append-to-body destroy-on-close :close-on-click-modal="false" align-center @closed="reset">
      <el-form label-position="top" class="editor" :disabled="!!busy" @submit.prevent>
        <div class="pair">
          <el-form-item label="供应商名称"><el-input v-model="draft.name" maxlength="80" placeholder="例如 主用模型" /></el-form-item>
          <el-form-item label="接口协议">
            <el-select v-model="draft.protocol" @change="changeProtocol">
              <el-option label="OpenAI 兼容" value="openai" />
              <el-option label="Anthropic" value="anthropic" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="API 基础地址">
          <el-input v-model="draft.base_url" :placeholder="defaults[draft.protocol]" autocomplete="off" />
          <small>包含服务商要求的路径前缀，例如 /v1。系统会拼接 {{ draft.protocol === 'openai' ? '/chat/completions' : '/messages' }}。</small>
        </el-form-item>
        <el-form-item label="API Key">
          <el-input v-model="draft.key" type="password" show-password autocomplete="new-password"
                    :placeholder="reuse ? '已保存，留空沿用原密钥' : '请输入此地址对应的密钥'" />
        </el-form-item>
        <el-form-item label="模型 ID">
          <div class="model-line">
            <el-autocomplete v-model="draft.model" :fetch-suggestions="suggest" :debounce="0"
                             clearable placeholder="直接输入或从列表选择" />
            <el-button :loading="busy === 'models'" @click="probe('models')">获取模型</el-button>
          </div>
          <small v-if="models.length">已获取 {{ models.length }} 个模型，点击输入框选择或搜索。</small>
        </el-form-item>
        <div class="pair">
          <el-form-item label="超时（秒）">
            <el-input-number v-model="draft.timeout" :min="1" :max="86400" :precision="0" controls-position="right" />
            <small>推荐 600 秒，单次最多 {{ budgetSeconds }} 秒</small>
          </el-form-item>
          <el-form-item label="最大输出 Tokens">
            <el-input-number v-model="draft.max_tokens" :min="1" :max="2147483647" :precision="0" controls-position="right" />
            <small>推荐 16,384，按模型上限调整</small>
          </el-form-item>
        </div>
      </el-form>
      <template #footer>
        <div class="dialog-actions">
          <el-button :loading="busy === 'test'" :disabled="!!busy" @click="probe('test')">测试连接</el-button>
          <span>
            <el-button @click="opened = false">取消</el-button>
            <el-button type="primary" :disabled="!!busy" @click="apply">确认</el-button>
          </span>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { Icon } from '@iconify/vue'
import { ElMessage } from 'element-plus'
import http from '../../api'

const rows = defineModel({ type: Array, required: true })
const budgetSeconds = 2280 // 与服务端 ai_timeout.AI_BUDGET_SECONDS 一致
const active = computed(() => rows.value.filter(p => p.enabled))
const defaults = { openai: 'https://api.openai.com/v1', anthropic: 'https://api.anthropic.com/v1' }
const opened = ref(false)
const draft = ref({})
const index = ref(-1)
const busy = ref('')
const models = ref([])
let controller
const reuse = computed(() => draft.value.key_set && draft.value.base_url.trim().replace(/\/+$/, '') === draft.value.savedUrl
  && draft.value.protocol === draft.value.savedProtocol)

function move(i, step) {
  const next = [...rows.value]
  next.splice(i + step, 0, next.splice(i, 1)[0])
  rows.value = next
}

function edit(i) {
  index.value = i
  const current = rows.value[i]
  draft.value = current ? { ...current } : {
    id: Date.now().toString(36) + Math.random().toString(36).slice(2),
    name: '', protocol: 'openai', base_url: defaults.openai, key: '', model: '',
    timeout: 600, max_tokens: 16384, enabled: true,
  }
  opened.value = true
}
function reset() {
  controller?.abort()
  draft.value = {}
  models.value = []
}

function changeProtocol(protocol) {
  if (Object.values(defaults).includes(draft.value.base_url)) draft.value.base_url = defaults[protocol]
  draft.value.key = ''
  draft.value.model = ''
}

watch(() => [draft.value.protocol, draft.value.base_url, draft.value.key], () => { models.value = [] })

function suggest(query, done) {
  const match = models.value.includes(query) ? models.value
    : models.value.filter(m => m.toLowerCase().includes(query.toLowerCase()))
  done((match.length ? match : models.value).map(value => ({ value })))
}

function valid(listing) {
  const p = draft.value
  if (!p.name.trim() || !p.base_url.trim() || (!reuse.value && !p.key?.trim()) ||
      (!listing && !p.model.trim()) || !p.timeout || !p.max_tokens) {
    ElMessage.warning('请填写完整配置。变更地址或协议后需重新输入密钥。')
    return false
  }
  return true
}

async function probe(action) {
  if (!valid(action === 'models')) return
  busy.value = action
  controller = new AbortController()
  try {
    const data = await http.post('/settings/ai-providers/' + action, draft.value,
      { timeout: 0, signal: controller.signal })
    if (action === 'models') {
      models.value = data.models
      if (!models.value.length) ElMessage.warning('未返回模型，可手动输入 ID')
      else if (models.value.length === 1 && !draft.value.model) draft.value.model = models.value[0]
    } else ElMessage.success('连接成功 · ' + data.model)
  } catch { /* 请求拦截器统一提示 */ }
  finally { busy.value = '' }
}

function apply() {
  if (!valid(false)) return
  const p = { ...draft.value }
  if (index.value < 0) rows.value.push(p)
  else rows.value.splice(index.value, 1, p)
  opened.value = false
}
</script>

<style scoped>
.providers { min-width: 0; }
.settings-section-head, .dialog-actions, .provider-row, .line, .actions, .hint, .model-line {
  display: flex; align-items: center; gap: 10px;
}
.settings-section-head, .dialog-actions { justify-content: space-between; }
.settings-section-head { flex-wrap: wrap; margin-bottom: 14px; }
.settings-section-head > div { flex: 1 1 320px; }
.provider-row { padding: 15px 0; border-top: 1px solid var(--border); gap: 16px; flex-wrap: wrap; }
.rank { display: grid; place-items: center; width: 30px; height: 30px; border-radius: 9px; font-weight: 600; background: var(--card-2); }
.first { color: var(--brand); background: var(--brand-weak); }
.identity { min-width: 0; flex: 1 1 160px; overflow-wrap: anywhere; }
.meta, .limits, .hint, small { font-size: 12px; color: var(--text-2); line-height: 1.6; }
.meta { margin-top: 4px; }
.hint { padding: 10px 12px; background: var(--card-2); border-radius: 8px; }
.actions { margin-left: auto; }
.actions .el-button + .el-button { margin-left: 0; }
.actions .el-button-group .el-button { padding-inline: 9px; }
.editor { max-height: 65vh; overflow-y: auto; padding: 2px; }
.pair { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 12px; }
.model-line, .editor :deep(.el-input-number) { width: 100%; }
.model-line :deep(.el-autocomplete) { flex: 1; min-width: 0; }
small { display: block; margin-top: 5px; }
@media (max-width: 600px) {
  .provider-row { gap: 8px; }
  .actions { width: 100%; justify-content: space-between; }
  .limits { width: 100%; padding-left: 38px; }
  .pair { grid-template-columns: 1fr; gap: 0; }
}
</style>
