import {
  computed,
  nextTick,
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
  toRaw,
  watch,
} from "vue";
import { api, errorMessage, type Row, type Snapshot } from "../api";
import type { ListView } from "../submissionNavigation";

export type TableResult = {
  items: Row[];
  total: number;
  fields: string[];
  sortable: string[];
  searchable: string[];
};

type TableProps = {
  dataset: string;
  id?: string;
  pendingMetadataOnly?: boolean;
  snapshot: Snapshot | null;
};

export function useDataTableList(props: TableProps, restored?: ListView) {
  const result = ref<TableResult>({
    items: [],
    total: 0,
    fields: [],
    sortable: [],
    searchable: [],
  });
  const hiddenFields = ref<string[]>([...(restored?.hiddenFields ?? [])]);
  const visibleFields = computed(() =>
    result.value.fields.filter((field) => !hiddenFields.value.includes(field)),
  );
  const search = ref(restored?.search ?? "");
  const searchInput = ref<HTMLInputElement | null>(null);
  const filterField = ref(
    restored?.filterField ?? (props.pendingMetadataOnly ? "state" : ""),
  );
  const operator = ref(
    restored?.operator ?? (props.pendingMetadataOnly ? "eq" : "contains"),
  );
  const filterValue = ref(
    restored?.filterValue ??
      (props.pendingMetadataOnly ? "pending_metadata" : ""),
  );
  const appliedFilter = ref<Record<string, unknown> | null>(
    restored
      ? restored.appliedFilter
      : props.pendingMetadataOnly
        ? { state: { eq: "pending_metadata" } }
        : null,
  );
  const skip = ref(restored?.skip ?? 0);
  const limit = ref(restored?.limit ?? 50);
  const displayedOffset = ref(0);
  const nextOffset = ref(0);
  const order = ref<ListView["order"]>(
    (restored?.order ?? []).map((item) => ({ ...item })),
  );
  const displayedView = shallowRef<ListView>();
  const displayedOrder = computed<ListView["order"]>(() =>
    displayedView.value?.order.length
      ? displayedView.value.order
      : [{ field: "created_at", direction: "desc" }],
  );
  const sortDirection = computed(() =>
    Object.fromEntries(
      displayedOrder.value.map(({ field, direction }) => [field, direction]),
    ),
  );
  const selected = ref<string[]>([]);
  const status = ref("Loading table…");
  const failed = ref(false);
  const moreFailed = ref(false);
  const busy = ref(false);
  const loadedRevision = ref<string | undefined>();
  const displayedQuery = ref("");
  const sentinel = ref<HTMLElement | null>(null);
  let sequence = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let observer: IntersectionObserver | undefined;
  let restoring = false;
  let mounted = true;
  const canLoadMore = computed(
    () =>
      result.value.items.length > 0 &&
      nextOffset.value < result.value.total &&
      Math.max(displayedOffset.value, nextOffset.value - 50) <= 1_000_000,
  );
  const latestRevision = computed(
    () => props.snapshot?.revisions[props.dataset],
  );
  const changed = computed(
    () =>
      !!latestRevision.value &&
      !!loadedRevision.value &&
      latestRevision.value !== loadedRevision.value,
  );
  watch(latestRevision, (value) => {
    if (!loadedRevision.value && value && !busy.value)
      loadedRevision.value = value;
  });

  async function load(append = false, retry = false) {
    if (
      append &&
      (busy.value || (failed.value && !retry) || !canLoadMore.value)
    )
      return;
    const request = ++sequence;
    const revision = latestRevision.value;
    busy.value = true;
    moreFailed.value = false;
    status.value = append
      ? "Loading more records…"
      : "Loading table… Previous rows remain until results arrive.";
    const overlap = append ? Math.min(50, result.value.items.length) : 0;
    const requestOffset = append
      ? Math.max(displayedOffset.value, nextOffset.value - overlap)
      : skip.value;
    const params = new URLSearchParams({
      skip: String(requestOffset),
      limit: String(
        append ? Math.min(100, overlap + limit.value) : limit.value,
      ),
    });
    let where: unknown = search.value.trim() || null;
    if (appliedFilter.value)
      where = where
        ? { and: [where, appliedFilter.value] }
        : appliedFilter.value;
    if (where) params.set("where", JSON.stringify(where));
    order.value.forEach((item) =>
      params.append("order_by", `${item.field}:${item.direction}`),
    );
    const view: ListView = {
      search: search.value,
      filterField: filterField.value,
      operator: operator.value,
      filterValue: filterValue.value,
      appliedFilter: toRaw(appliedFilter.value),
      order: order.value.map((item) => ({ ...item })),
      skip: skip.value,
      limit: limit.value,
      hiddenFields: [],
    };
    try {
      const data = await api<TableResult>(`/tables/${props.dataset}?${params}`);
      if (request !== sequence) return;
      if (append) {
        const positions = new Map(
          result.value.items.map((row, index) => [String(row.id), index]),
        );
        let anchor = data.items.length - 1;
        while (anchor >= 0 && !positions.has(String(data.items[anchor].id)))
          anchor--;
        let previousPosition = -1;
        let overlapStarted = false;
        let unsafeOverlap = anchor < 0;
        for (let index = 0; index <= anchor; index++) {
          const position = positions.get(String(data.items[index].id));
          if (position === undefined) {
            if (overlapStarted) unsafeOverlap = true;
          } else {
            if (position <= previousPosition) unsafeOverlap = true;
            overlapStarted = true;
            previousPosition = position;
          }
        }
        if (unsafeOverlap) {
          status.value = "The table changed. Refresh to load more records.";
          failed.value = true;
          return;
        }
        nextOffset.value = requestOffset + data.items.length;
        result.value = {
          ...data,
          items: [
            ...result.value.items,
            ...data.items
              .slice(anchor + 1)
              .filter((row) => !positions.has(String(row.id))),
          ],
        };
      } else {
        result.value = data;
        displayedQuery.value = params.toString();
        displayedView.value = view;
        displayedOffset.value = Number(params.get("skip"));
        nextOffset.value = displayedOffset.value + data.items.length;
        selected.value = [];
        loadedRevision.value =
          revision ?? (latestRevision.value ? "__unknown__" : undefined);
      }
      failed.value = false;
      status.value = `${data.total.toLocaleString()} ${where ? "matching " : ""}records.`;
    } catch (e) {
      if (request !== sequence) return;
      failed.value = true;
      moreFailed.value = append;
      status.value = `Table request failed: ${errorMessage(e)}. Previous rows may be outdated.`;
    } finally {
      if (request === sequence) {
        busy.value = false;
        await nextTick();
        if (sentinel.value && observer) {
          observer.unobserve(sentinel.value);
          observer.observe(sentinel.value);
        }
      }
    }
  }

  function searchChanged() {
    if (timer) clearTimeout(timer);
    sequence++;
    selected.value = [];
    busy.value = true;
    status.value = "Preparing search…";
    timer = setTimeout(() => {
      skip.value = 0;
      void load();
    }, 350);
  }

  function searchNow() {
    if (timer) clearTimeout(timer);
    skip.value = 0;
    void load();
  }

  function clearSearch() {
    search.value = "";
    searchInput.value?.focus();
    searchNow();
  }

  function applyFilter() {
    if (!filterField.value) return;
    appliedFilter.value = {
      [filterField.value]: {
        [operator.value]: ["is_null", "is_not_null"].includes(operator.value)
          ? true
          : filterValue.value,
      },
    };
    skip.value = 0;
    void load();
  }

  function clearFilter() {
    appliedFilter.value = null;
    filterField.value = "";
    filterValue.value = "";
    skip.value = 0;
    void load();
  }

  function sort(field: string, multi: boolean) {
    const existing = order.value.find((item) => item.field === field);
    const entry = {
      field,
      direction: existing?.direction === "asc" ? "desc" : "asc",
    } as const;
    order.value = !multi
      ? [entry]
      : existing
        ? order.value.map((item) => (item.field === field ? entry : item))
        : [...order.value, entry];
    if (timer) clearTimeout(timer);
    skip.value = 0;
    void load();
  }

  function toggleColumn(field: string) {
    if (field === "id") return;
    hiddenFields.value = hiddenFields.value.includes(field)
      ? hiddenFields.value.filter((hidden) => hidden !== field)
      : [...hiddenFields.value, field];
  }

  onMounted(() => {
    if (props.id) return;
    if (typeof IntersectionObserver !== "undefined") {
      observer = new IntersectionObserver(
        (entries) => {
          if (!restoring && entries.some((entry) => entry.isIntersecting))
            void load(true);
        },
        { rootMargin: "200px" },
      );
      if (sentinel.value) observer.observe(sentinel.value);
    }
    void (async () => {
      restoring = true;
      await load();
      while (
        mounted &&
        restored?.loadedCount &&
        result.value.items.length < restored.loadedCount &&
        canLoadMore.value &&
        !busy.value &&
        !failed.value
      ) {
        const count = result.value.items.length;
        await load(true);
        if (result.value.items.length === count) break;
      }
      if (mounted && restored?.scrollY !== undefined) {
        await nextTick();
        window.scrollTo(0, restored.scrollY);
      }
      restoring = false;
      if (mounted && sentinel.value && observer) {
        observer.unobserve(sentinel.value);
        observer.observe(sentinel.value);
      }
    })();
  });
  onUnmounted(() => {
    mounted = false;
    observer?.disconnect();
    sequence++;
    if (timer) clearTimeout(timer);
  });

  return {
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
  };
}
