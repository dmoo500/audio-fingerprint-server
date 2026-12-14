<script setup lang="ts">
import DataTableDetail from "./DataTableDetail.vue";
import DataTableFilter from "./DataTableFilter.vue";
import { ChevronDown, Eye, RotateCw, Search, Trash2, X } from "@lucide/vue";
import { computed, ref } from "vue";
import { display, type Row, type Snapshot } from "../api";
import { useDataTableList } from "../composables/useDataTableList";
import { useSubmissionActions } from "../composables/useSubmissionActions";
import type { SubmissionNavigation } from "../submissionNavigation";

const props = defineProps<{
  dataset: string;
  id?: string;
  pendingMetadataOnly?: boolean;
  listPath?: string;
  submissionNavigation?: SubmissionNavigation | null;
  snapshot: Snapshot | null;
}>();
const emit = defineEmits<{
  navigate: [path: string];
  browse: [path: string, context: SubmissionNavigation];
}>();
const context = computed(() =>
  props.submissionNavigation?.dataset === props.dataset
    ? props.submissionNavigation
    : undefined,
);
const restored = !props.id ? context.value?.view : undefined;
const {
  result,
  hiddenFields,
  visibleFields,
  search,
  searchInput,
  filterField,
  operator,
  filterValue,
  appliedFilter,
  displayedOffset,
  nextOffset,
  displayedView,
  displayedQuery,
  displayedOrder,
  sortDirection,
  selected,
  status,
  failed,
  moreFailed,
  busy,
  sentinel,
  canLoadMore,
  changed,
  load,
  searchChanged,
  searchNow,
  clearSearch,
  applyFilter,
  clearFilter,
  sort,
  toggleColumn,
} = useDataTableList(props, restored);
const action = useSubmissionActions(
  props,
  { busy, failed, status },
  () => load(),
  () => !failed.value,
);
const labels: Record<string, string> = {
  submissions: "Submissions",
  unresolved: "Unresolved ISRC submissions",
  references: "References",
};
const columnLabels: Record<string, string> = {
  id: "ID",
  isrc: "ISRC",
  recording_mbid: "Recording MBID",
  created_at: "Created (UTC)",
  reference_id: "Reference ID",
};
function columnLabel(field: string) {
  return columnLabels[field] ?? field.replaceAll("_", " ");
}
const expandedCell = ref({ label: "", value: "" });
const cellDialog = ref<HTMLDialogElement | null>(null);

function cellPreview(value: string, field: string) {
  const identifier = ["id", "reference_id", "recording_mbid"].includes(field);
  const limit = identifier ? 16 : field === "error" ? 36 : 28;
  const chars = Array.from(value.replace(/\s+/g, " ").trim());
  if (chars.length <= limit) return chars.join("");
  return identifier
    ? `${chars.slice(0, 10).join("")}…${chars.slice(-5).join("")}`
    : `${chars.slice(0, limit - 1).join("")}…`;
}

function showCell(field: string, value: string) {
  expandedCell.value = { label: columnLabel(field), value };
  cellDialog.value?.showModal();
}

const title = computed(() => labels[props.dataset] ?? props.dataset);
function visibleCells(row: Row) {
  return visibleFields.value.map((field) => {
    const value = display(row[field], field);
    return { field, value, preview: cellPreview(value, field) };
  });
}
function detailPath(id: string) {
  return `/admin/${props.dataset}/detail/${encodeURIComponent(id)}`;
}
function openDetail(id: string) {
  const path = detailPath(id);
  if (!displayedView.value) {
    emit("navigate", path);
    return;
  }
  const listPath = props.listPath ?? `/admin/${props.dataset}/list`;
  const current: SubmissionNavigation = {
    dataset: props.dataset,
    listPath,
    view: {
      ...displayedView.value,
      hiddenFields: [...hiddenFields.value],
      loadedCount: result.value.items.length,
      scrollY: window.scrollY,
    },
    query: displayedQuery.value,
    offset: displayedOffset.value,
    ids: result.value.items.map((row) => String(row.id)),
    total: result.value.total,
  };
  emit("browse", path, current);
}
</script>

<template>
  <h1>{{ title }}{{ id ? " detail" : "" }}</h1>
  <DataTableDetail
    v-if="id"
    :id="id"
    :dataset="dataset"
    :title="title"
    :submission-navigation="submissionNavigation"
    @navigate="emit('navigate', $event)"
    @browse="(path, navigation) => emit('browse', path, navigation)"
  />
  <template v-else>
    <p v-if="status" :class="failed ? 'alert error' : 'muted'" role="status">
      {{ status }}
    </p>
    <div class="actions">
      <button
        class="secondary"
        :disabled="busy || (!changed && !failed)"
        @click="load()"
      >
        {{
          failed
            ? "Retry table refresh"
            : changed
              ? "Data may have changed — refresh"
              : "Table is up to date"
        }}</button
      ><span class="muted"
        >Updates never replace your current rows automatically.</span
      >
    </div>
    <p class="muted">
      Search covers all records and ignores case, spaces and punctuation.
      Advanced filters use literal matching. Click a heading to sort;
      Shift-click adds another sort column.
    </p>
    <div class="card table-card">
      <div class="table-tools">
        <details v-if="result.fields.length" class="table-disclosure">
          <summary>
            <Eye :size="16" aria-hidden="true" />
            Show/Hide columns
            <ChevronDown :size="14" aria-hidden="true" />
          </summary>
          <div class="column-options">
            <label v-for="field in result.fields" :key="field">
              <input
                type="checkbox"
                :checked="!hiddenFields.includes(field)"
                :disabled="field === 'id'"
                @change="toggleColumn(field)"
              />
              {{ columnLabel(field) }}
            </label>
          </div>
        </details>
        <DataTableFilter
          v-model:field="filterField"
          v-model:operator="operator"
          v-model:value="filterValue"
          :fields="result.searchable"
          :active="!!appliedFilter"
          @apply="applyFilter"
          @clear="clearFilter"
        />
      </div>
      <div class="table-controls">
        <div class="table-search">
          <Search :size="18" aria-hidden="true" />
          <input
            ref="searchInput"
            v-model="search"
            aria-label="Search"
            placeholder="Search…"
            maxlength="200"
            type="search"
            @input="searchChanged"
            @keydown.enter.prevent="searchNow"
          />
          <button
            v-if="search"
            class="clear-search"
            type="button"
            aria-label="Clear search"
            title="Clear search"
            @click="clearSearch"
          >
            <X :size="16" aria-hidden="true" />
          </button>
        </div>
      </div>
      <div
        v-if="dataset !== 'references' && selected.length"
        class="table-controls table-bulk"
      >
        <button
          class="secondary"
          :disabled="
            !selected.length || selected.length > 100 || busy || failed
          "
          @click="action('retry', selected)"
        >
          Retry selected</button
        ><button
          class="danger"
          :disabled="
            !selected.length || selected.length > 100 || busy || failed
          "
          @click="action('delete', selected)"
        >
          Delete selected</button
        ><span
          >{{ selected.length }} selected<span v-if="selected.length > 100">
            — select at most 100 for an action</span
          ></span
        >
      </div>
      <div
        class="table-wrap"
        tabindex="0"
        role="region"
        :aria-label="`${title} table`"
        :aria-busy="busy"
      >
        <table class="records-table" :aria-label="title">
          <thead>
            <tr>
              <th v-if="dataset !== 'references'">
                <input
                  type="checkbox"
                  aria-label="Select all loaded rows"
                  :checked="
                    result.items.length > 0 &&
                    selected.length === result.items.length
                  "
                  @change="
                    selected = ($event.target as HTMLInputElement).checked
                      ? result.items.map((row) => String(row.id))
                      : []
                  "
                />
              </th>
              <th
                scope="col"
                class="row-actions-heading"
                aria-label="Row actions"
              ></th>
              <th scope="col" class="artwork-cell">Artwork</th>
              <th
                v-for="field in visibleFields"
                :key="field"
                scope="col"
                :aria-sort="
                  displayedOrder[0]?.field === field
                    ? displayedOrder[0].direction === 'asc'
                      ? 'ascending'
                      : 'descending'
                    : undefined
                "
              >
                <button
                  v-if="result.sortable.includes(field)"
                  class="sort"
                  @click="sort(field, $event.shiftKey)"
                >
                  {{ columnLabel(field) }}
                  <svg
                    class="sort-indicator"
                    :data-direction="sortDirection[field]"
                    width="10"
                    height="16"
                    viewBox="0 0 10 16"
                    aria-hidden="true"
                  >
                    <path d="M5 1 9 7H1Z" />
                    <path d="M1 9h8l-4 6Z" />
                  </svg>
                </button>
                <template v-else>{{ columnLabel(field) }}</template>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in result.items" :key="String(row.id)">
              <td v-if="dataset !== 'references'">
                <input
                  v-model="selected"
                  type="checkbox"
                  :value="String(row.id)"
                  :aria-label="`Select ${row.id}`"
                />
              </td>
              <td class="row-actions-cell">
                <div class="row-actions">
                  <a
                    :href="detailPath(String(row.id))"
                    :aria-label="`View ${row.id}`"
                    title="View details"
                    @click.exact.prevent="openDetail(String(row.id))"
                  >
                    <Eye :size="16" aria-hidden="true" />
                  </a>
                  <template v-if="dataset !== 'references'">
                    <button
                      type="button"
                      :aria-label="`Retry ${row.id}`"
                      title="Retry submission"
                      :disabled="busy || failed"
                      @click="action('retry', [String(row.id)])"
                    >
                      <RotateCw :size="16" aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      :aria-label="`Delete ${row.id}`"
                      title="Delete submission"
                      :disabled="busy || failed"
                      @click="action('delete', [String(row.id)])"
                    >
                      <Trash2 :size="16" aria-hidden="true" />
                    </button>
                  </template>
                </div>
              </td>
              <td class="artwork-cell">
                <img
                  v-if="typeof row.artwork_url === 'string'"
                  :key="row.artwork_url"
                  :src="row.artwork_url"
                  alt="Album cover"
                  width="28"
                  height="28"
                  loading="lazy"
                  referrerpolicy="no-referrer"
                />
              </td>
              <td
                v-for="{ field, value, preview } in visibleCells(row)"
                :key="field"
                class="record-value"
                :class="{ 'empty-cell': row[field] == null }"
                :data-field="field"
                :title="value"
              >
                <a
                  v-if="field === 'id'"
                  :href="detailPath(String(row.id))"
                  :aria-label="value"
                  @click.exact.prevent="openDetail(String(row.id))"
                  >{{ preview }}</a
                >
                <button
                  v-else-if="preview !== value"
                  type="button"
                  class="expand-cell"
                  aria-haspopup="dialog"
                  :aria-label="`Show full ${columnLabel(field)}`"
                  @click="showCell(field, value)"
                >
                  {{ preview }}
                </button>
                <span v-else>{{ value }}</span>
              </td>
            </tr>
            <tr v-if="!result.items.length">
              <td
                :colspan="
                  Math.max(
                    1,
                    visibleFields.length + 2 + Number(dataset !== 'references'),
                  )
                "
              >
                {{
                  busy
                    ? "Loading records…"
                    : failed
                      ? "Records could not be loaded."
                      : "No records found."
                }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="table-footer">
        <span
          v-if="changed || displayedOffset + result.items.length > result.total"
          >{{ result.items.length }} loaded; last reported total:
          {{ result.total }}</span
        >
        <span v-else
          >Showing {{ result.items.length ? displayedOffset + 1 : 0 }} to
          {{ result.items.length ? displayedOffset + result.items.length : 0 }}
          of {{ result.total }} entries</span
        >
        <button
          v-if="canLoadMore"
          class="secondary"
          :disabled="busy || (failed && !moreFailed)"
          @click="load(true, moreFailed)"
        >
          {{ moreFailed ? "Retry loading more" : "Load more" }}
        </button>
        <span v-else-if="nextOffset < result.total"
          >Use search or filters to narrow the results.</span
        >
      </div>
      <div ref="sentinel" aria-hidden="true"></div>
    </div>
    <dialog
      ref="cellDialog"
      class="cell-dialog"
      :aria-label="`Full value: ${expandedCell.label}`"
      @keydown.esc.prevent.stop="cellDialog?.close()"
    >
      <h2>{{ expandedCell.label }}</h2>
      <p>{{ expandedCell.value }}</p>
      <button
        type="button"
        class="secondary"
        autofocus
        @click="cellDialog?.close()"
      >
        Close
      </button>
    </dialog>
  </template>
</template>
