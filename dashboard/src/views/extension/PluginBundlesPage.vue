<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { pluginBundleApi } from "@/api/v1";
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { askForConfirmation, useConfirmDialog } from "@/utils/confirmDialog";
import { resolveErrorMessage } from "@/utils/errorUtils";
import { useToast } from "@/utils/toast";

interface ConfigChange {
  path: string[];
  old?: unknown;
  new: unknown;
}

const { t } = useI18n();
const { tm } = useModuleI18n("features/extension");
const toast = useToast();
const confirmDialog = useConfirmDialog();

const manifestUrl = ref("");
const loading = ref(false);
const busy = ref(false);
const installed = ref<any[]>([]);
const market = ref<{ bundles: any[]; errors: any[] }>({
  bundles: [],
  errors: [],
});
const sources = ref<{ name: string; url: string }[]>([]);
const sourceDialog = ref(false);
const sourceUrl = ref("");
const sourceName = ref("");
const preview = ref<any>(null);
const uninstallTarget = ref<any>(null);
const removePlugins = ref(false);

const actionColors: Record<string, string> = {
  install: "success",
  update: "info",
  keep: "default",
  blocked: "error",
};
const installedVersions = computed(
  () => new Map(installed.value.map((bundle) => [bundle.id, bundle.version])),
);

function githubProxy() {
  return localStorage.getItem("githubProxyRadioValue") === "1"
    ? localStorage.getItem("selectedGitHubProxy") || undefined
    : undefined;
}

// Plugin endpoints report failures as HTTP 200 with an error status.
async function request(call: Promise<any>) {
  const { data } = await call;
  if (data.status === "error") throw new Error(data.message);
  return data.data;
}

async function run(task: () => Promise<void>) {
  busy.value = true;
  try {
    await task();
  } catch (error) {
    toast.error(resolveErrorMessage(error, tm("bundles.failed")));
  } finally {
    busy.value = false;
  }
}

async function refresh() {
  loading.value = true;
  try {
    const [bundles, sourceList, offered] = await Promise.all([
      request(pluginBundleApi.list()),
      request(pluginBundleApi.sources()),
      request(pluginBundleApi.market(githubProxy())),
    ]);
    installed.value = bundles.bundles;
    sources.value = sourceList.sources;
    market.value = offered;
  } catch (error) {
    toast.error(resolveErrorMessage(error, tm("bundles.failed")));
  } finally {
    loading.value = false;
  }
}

function openPreview(url: string) {
  return run(async () => {
    preview.value = await request(
      pluginBundleApi.preview({ url, proxy: githubProxy() }),
    );
  });
}

function install() {
  return run(async () => {
    const { results } = await request(
      pluginBundleApi.install({
        url: preview.value.url,
        digest: preview.value.digest,
        proxy: githubProxy(),
      }),
    );
    preview.value = null;
    reportResults(results, tm("bundles.installed"));
    await refresh();
  });
}

function uninstall() {
  return run(async () => {
    const { results } = await request(
      pluginBundleApi.uninstall({
        bundle_id: uninstallTarget.value.id,
        remove_plugins: removePlugins.value,
      }),
    );
    uninstallTarget.value = null;
    reportResults(results, tm("bundles.uninstalled"));
    await refresh();
  });
}

function reportResults(results: any[], message: string) {
  const notes = results.flatMap((result) => [
    ...(result.error ? [`${result.name}: ${result.error}`] : []),
    ...(result.ignored?.length
      ? [`${result.name}: ${describeIgnored(result.ignored)}`]
      : []),
  ]);
  if (notes.length) {
    toast.warning([message, ...notes].join("\n"));
  } else {
    toast.success(message);
  }
}

function describeIgnored(paths: string[][]) {
  return tm("bundles.ignored", {
    keys: paths.map((path) => path.join(".")).join(", "),
  });
}

function openUninstall(bundle: any) {
  removePlugins.value = false;
  uninstallTarget.value = bundle;
}

function addSource() {
  return run(async () => {
    await request(
      pluginBundleApi.addSource({
        url: sourceUrl.value.trim(),
        name: sourceName.value.trim() || undefined,
      }),
    );
    sourceUrl.value = "";
    sourceName.value = "";
    await refresh();
  });
}

async function removeSource(source: { name: string; url: string }) {
  const message = tm("bundles.removeSourceConfirm", { name: source.name });
  if (!(await askForConfirmation(message, confirmDialog))) return;
  await run(async () => {
    await request(pluginBundleApi.removeSource(source.url));
    await refresh();
  });
}

function formatValue(value: unknown) {
  return typeof value === "string" ? value || '""' : JSON.stringify(value);
}

function describeChange(change: ConfigChange) {
  const value = formatValue(change.new);
  return "old" in change ? `${formatValue(change.old)} → ${value}` : value;
}

onMounted(refresh);
</script>

<template>
  <div class="bundles-page">
    <div class="d-flex align-start flex-wrap ga-3 pt-4 pb-4 mb-2">
      <div class="flex-grow-1">
        <h2 class="text-h2 mb-1">{{ tm("bundles.title") }}</h2>
        <div class="text-body-2 text-medium-emphasis">
          {{ tm("bundles.description") }}
        </div>
      </div>
      <v-btn
        variant="tonal"
        prepend-icon="mdi-source-branch"
        @click="sourceDialog = true"
      >
        {{ tm("bundles.manageSources") }}
      </v-btn>
    </div>

    <v-form
      class="d-flex align-center ga-2 mb-6"
      @submit.prevent="openPreview(manifestUrl.trim())"
    >
      <v-text-field
        v-model="manifestUrl"
        :label="tm('bundles.manifestUrl')"
        placeholder="https://"
        density="compact"
        variant="outlined"
        hide-details
      />
      <v-btn
        type="submit"
        color="primary"
        variant="flat"
        :loading="busy"
        :disabled="!manifestUrl.trim()"
      >
        {{ tm("bundles.preview") }}
      </v-btn>
    </v-form>

    <v-progress-linear v-if="loading" indeterminate class="mb-4" />

    <template v-if="installed.length">
      <h3 class="text-h4 mb-3">{{ tm("bundles.installedTitle") }}</h3>
      <v-card
        v-for="bundle in installed"
        :key="bundle.id"
        variant="outlined"
        class="mb-3"
      >
        <v-card-item>
          <v-card-title>{{ bundle.display_name || bundle.id }}</v-card-title>
          <v-card-subtitle>
            {{ bundle.id }} {{ bundle.version }}
          </v-card-subtitle>
          <template #append>
            <v-btn
              variant="text"
              :disabled="busy"
              @click="openPreview(bundle.url)"
            >
              {{ tm("bundles.checkAgain") }}
            </v-btn>
            <v-btn
              variant="text"
              color="error"
              :disabled="busy"
              @click="openUninstall(bundle)"
            >
              {{ tm("buttons.uninstall") }}
            </v-btn>
          </template>
        </v-card-item>
        <v-card-text>
          <v-chip
            v-for="plugin in bundle.plugins"
            :key="plugin.name"
            size="small"
            class="mr-2 mb-1"
          >
            {{ plugin.name }}
          </v-chip>
        </v-card-text>
      </v-card>
    </template>

    <h3 class="text-h4 mt-6 mb-3">{{ tm("bundles.marketTitle") }}</h3>
    <v-alert
      v-for="failure in market.errors"
      :key="failure.source.url"
      type="warning"
      variant="tonal"
      density="compact"
      class="mb-3"
    >
      {{ failure.source.name }}: {{ failure.message }}
    </v-alert>
    <div
      v-if="!loading && !market.bundles.length"
      class="text-body-2 text-medium-emphasis"
    >
      {{ tm("bundles.empty") }}
    </div>
    <v-card
      v-for="bundle in market.bundles"
      :key="bundle.url"
      variant="outlined"
      class="mb-3"
    >
      <v-card-item>
        <v-card-title>{{ bundle.display_name || bundle.id }}</v-card-title>
        <v-card-subtitle>
          {{ bundle.id }} {{ bundle.version }} · {{ bundle.source.name }}
        </v-card-subtitle>
        <template #append>
          <v-chip
            v-if="installedVersions.has(bundle.id)"
            size="small"
            class="mr-2"
          >
            {{ tm("bundles.installedTitle") }}
            {{ installedVersions.get(bundle.id) }}
          </v-chip>
          <v-btn
            color="primary"
            variant="tonal"
            :disabled="busy"
            @click="openPreview(bundle.url)"
          >
            {{ tm("bundles.preview") }}
          </v-btn>
        </template>
      </v-card-item>
      <v-card-text v-if="bundle.description">
        {{ bundle.description }}
      </v-card-text>
    </v-card>

    <v-dialog
      :model-value="!!preview"
      max-width="760"
      scrollable
      :persistent="busy"
      @update:model-value="preview = null"
    >
      <v-card v-if="preview">
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ preview.display_name || preview.id }} {{ preview.version }}
        </v-card-title>
        <v-card-text>
          <p v-if="preview.description" class="mb-3">
            {{ preview.description }}
          </p>
          <v-alert
            :type="preview.installable ? 'warning' : 'error'"
            variant="tonal"
            density="compact"
            class="mb-4"
          >
            {{
              preview.installable
                ? tm("bundles.trustWarning")
                : tm("bundles.notInstallable")
            }}
          </v-alert>
          <section
            v-for="plugin in preview.plugins"
            :key="plugin.name"
            class="mb-5"
          >
            <div class="d-flex align-center flex-wrap ga-2 mb-1">
              <strong>{{ plugin.name }}</strong>
              <v-chip size="small" :color="actionColors[plugin.action]">
                {{ tm(`bundles.actions.${plugin.action}`) }}
              </v-chip>
              <v-chip v-if="!plugin.required" size="small" variant="outlined">
                {{ tm("bundles.optional") }}
              </v-chip>
              <span class="text-caption text-medium-emphasis">
                {{
                  plugin.current_version &&
                  plugin.current_version !== plugin.target_version
                    ? `${plugin.current_version} → ${plugin.target_version}`
                    : plugin.target_version
                }}
              </span>
            </div>
            <div v-if="plugin.reason" class="text-body-2 text-error">
              {{ plugin.reason }}
            </div>
            <table v-if="plugin.changes.length" class="bundle-changes">
              <tbody>
                <tr v-for="change in plugin.changes" :key="change.path.join('.')">
                  <th scope="row">{{ change.path.join(".") }}</th>
                  <td>{{ describeChange(change) }}</td>
                </tr>
              </tbody>
            </table>
            <div
              v-if="plugin.ignored.length"
              class="text-caption text-medium-emphasis"
            >
              {{ describeIgnored(plugin.ignored) }}
            </div>
          </section>
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" :disabled="busy" @click="preview = null">
            {{ t("core.common.cancel") }}
          </v-btn>
          <v-btn
            color="primary"
            variant="flat"
            :loading="busy"
            :disabled="!preview.installable"
            @click="install"
          >
            {{ tm("bundles.confirmInstall") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog
      :model-value="!!uninstallTarget"
      max-width="500"
      :persistent="busy"
      @update:model-value="uninstallTarget = null"
    >
      <v-card v-if="uninstallTarget">
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm("bundles.uninstallTitle") }}
        </v-card-title>
        <v-card-text>
          <p class="mb-3">{{ tm("bundles.uninstallHint") }}</p>
          <v-checkbox
            v-model="removePlugins"
            :label="tm('bundles.removePlugins')"
            color="error"
            hide-details
          />
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn
            variant="text"
            :disabled="busy"
            @click="uninstallTarget = null"
          >
            {{ t("core.common.cancel") }}
          </v-btn>
          <v-btn color="error" variant="flat" :loading="busy" @click="uninstall">
            {{ tm("buttons.uninstall") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="sourceDialog" max-width="600">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm("bundles.manageSources") }}
        </v-card-title>
        <v-card-text>
          <v-list v-if="sources.length" class="mb-3">
            <v-list-item
              v-for="source in sources"
              :key="source.url"
              :title="source.name"
              :subtitle="source.url"
            >
              <template #append>
                <v-btn
                  icon="mdi-delete-outline"
                  variant="text"
                  size="small"
                  :aria-label="t('core.common.delete')"
                  :disabled="busy"
                  @click="removeSource(source)"
                />
              </template>
            </v-list-item>
          </v-list>
          <v-form @submit.prevent="addSource">
            <v-text-field
              v-model="sourceUrl"
              :label="tm('bundles.sourceUrl')"
              placeholder="https://"
              density="compact"
              variant="outlined"
            />
            <v-text-field
              v-model="sourceName"
              :label="tm('bundles.sourceName')"
              density="compact"
              variant="outlined"
            />
            <v-btn
              type="submit"
              color="primary"
              variant="flat"
              :loading="busy"
              :disabled="!sourceUrl.trim()"
            >
              {{ t("core.common.add") }}
            </v-btn>
          </v-form>
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" @click="sourceDialog = false">
            {{ t("core.common.close") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<style scoped>
.bundles-page {
  margin: 0 auto;
  max-width: 1200px;
  padding: 0 12px;
  width: 100%;
}

.bundle-changes {
  border-collapse: collapse;
  font-size: 0.8125rem;
  width: 100%;
}

.bundle-changes th,
.bundle-changes td {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  overflow-wrap: anywhere;
  padding: 6px 8px 6px 0;
  text-align: left;
  vertical-align: top;
}

.bundle-changes th {
  font-weight: 500;
  width: 40%;
}
</style>
