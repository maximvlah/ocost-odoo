import { _t } from "@web/core/l10n/translation";
import { defaultCommandItemProps } from "@web/core/commands/command_palette";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

import { fit } from "./search";

import { Component, t, useProps } from "@odoo/owl";

const NAMESPACE = ">";

/** One document in Ctrl K: its name, its page and the words found. */
export class OcostCommand extends Component {
    static template = "ocost.Command";
    props = useProps({ ...defaultCommandItemProps, result: t.object() });

    fit(result) {
        return fit(result);
    }
}

registry.category("command_setup").add(NAMESPACE, {
    debounceDelay: 300,
    emptyMessage: _t("No document found"),
    name: _t("documents"),
    placeholder: _t("Search every document…"),
});
const categories = registry.category("command_categories");
categories.add("ocost_documents", { namespace: NAMESPACE, name: _t("Documents (Ocost)") });
categories.add("ocost_records", { namespace: NAMESPACE, name: _t("Records (Odoo)") });

async function find(orm, action, searchValue) {
    const query = searchValue.trim();
    if (query.length < 2) {
        return [];
    }
    const call = (method, ...args) =>
        orm.silent.call("ocost.connection", method, args).catch(() => null);
    const [found, records] = await Promise.all([
        call("search_documents", query),
        call("search_records", query),
    ]);
    const open = (res_model, res_id) =>
        action.doAction({
            type: "ir.actions.act_window",
            res_model,
            res_id,
            views: [[false, "form"]],
        });
    const page = () =>
        action.doAction("ocost.action_search", { additionalContext: { ocost_query: query } });
    return [
        ...(found?.results || []).slice(0, 6).map((result) => ({
            Component: OcostCommand,
            category: "ocost_documents",
            name: result.name,
            props: { result },
            action: () => {
                const [record] = result.records;
                return void (record ? open(record.model, record.id) : page());
            },
        })),
        {
            category: "ocost_documents",
            name: _t("All documents for “%s”", query),
            action: () => void page(),
        },
        ...(records || []).map((record) => ({
            category: "ocost_records",
            name: `${record.name} (${record.label})`,
            action: () => void open(record.model, record.id),
        })),
    ];
}

const commandProvider = registry.category("command_provider");
commandProvider.add("ocost_documents", {
    namespace: NAMESPACE,
    provide: (options) =>
        find(useService("orm"), useService("action"), options.searchValue || ""),
});
// In the palette's first list one line, answered at once: a slower one would
// hold up Odoo's own commands. It goes on with the documents themselves.
commandProvider.add("ocost_ask", {
    provide: (options) => {
        const command = useService("command");
        // Named as it is typed, a space at its end too, or the palette drops it.
        const query = options.searchValue || "";
        return query.trim().length < 2
            ? []
            : [
                  {
                      name: _t("Search documents for “%s”", query),
                      action: () => {
                          // Once this palette has closed, the next one opens.
                          const searchValue = NAMESPACE + query;
                          setTimeout(() => command.openMainPalette({ searchValue }));
                      },
                  },
              ];
    },
});
