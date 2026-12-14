import type { Ref } from "vue";
import { api, errorMessage } from "../api";
import { useToast } from "./useToast";

type Operation = "retry" | "delete";

export function useSubmissionActions(
  props: { dataset: string },
  state: { busy: Ref<boolean>; failed: Ref<boolean>; status: Ref<string> },
  onSuccess: (operation: Operation) => void | Promise<void>,
  canAct: () => boolean = () => true,
) {
  const notify = useToast();

  return async function action(operation: Operation, ids: string[]) {
    if (!ids.length || ids.length > 100 || state.busy.value || !canAct())
      return;
    const explanation =
      operation === "delete"
        ? "Delete the selected submissions? Acoustic references and landmarks are retained."
        : "Retry the selected submissions? Queued and processing jobs cannot be changed.";
    if (!window.confirm(explanation)) return;
    state.busy.value = true;
    try {
      await api(`/tables/${props.dataset}/actions`, {
        operation,
        ids,
        confirmed: true,
      });
      notify(
        operation === "delete"
          ? "Selected submissions deleted."
          : "Selected submissions queued for retry.",
      );
      await onSuccess(operation);
    } catch (e) {
      state.status.value = errorMessage(e);
      state.failed.value = true;
    } finally {
      state.busy.value = false;
    }
  };
}
