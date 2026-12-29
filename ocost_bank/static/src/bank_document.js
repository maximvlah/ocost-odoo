import { BankRecKanbanController } from "@account_accountant/components/bank_reconciliation/kanban";
import { formatDate } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";
import { formatMonetary } from "@web/views/fields/formatters";

import { OcostBankDialog } from "./bank_dialog";

import { Component, onMounted, onWillStart, onWillUpdateProps, reactive, useState } from "@odoo/owl";

const MODEL = "account.bank.statement.line";

/** A payment on the page, as the dialog shows it and the server tells others. */
function paymentOf({ resId, data }) {
    return {
        id: resId,
        amount: formatMonetary(data.amount, { currencyId: data.currency_id[0] }),
        date: formatDate(data.date),
        name: data.partner_id?.[1] || "",
        text: data.payment_ref || "",
    };
}

/** What Ocost has for the payments on the page, asked for all of them at once
 * and beside the page, which never waits for it. */
const bankDocuments = {
    dependencies: ["orm", "action", "notification"],
    start(env, { orm, action, notification }) {
        const found = reactive({});
        const chosen = { id: null, lines: [] }; // for the page once it is open
        let waiting = new Set();
        async function answer() {
            const ids = [...waiting];
            waiting = new Set();
            const told = await orm.silent.call(MODEL, "ocost_documents", [ids]);
            for (const id of ids) {
                found[id] = told[id] || null;
            }
        }
        function ask(id) {
            if (!waiting.size) {
                setTimeout(answer);
            }
            waiting.add(id);
            found[id] ??= null;
        }
        /** Asked anew for the others that were offered these documents. */
        function taken(documents) {
            for (const [other, told] of Object.entries(found)) {
                if (told?.documents.some((d) => documents.includes(d.id))) {
                    ask(Number(other));
                }
            }
        }
        function open(ids) {
            return action.doAction({
                type: "ir.actions.act_window",
                res_model: "account.move",
                views: ids.length > 1 ? [[false, "list"], [false, "form"]] : [[false, "form"]],
                ...(ids.length > 1 ? { domain: [["id", "in", ids]] } : { res_id: ids[0] }),
            });
        }
        /** The documents' bills, for a payment: made where there is none, or
         * the checks that a person has to see first. */
        async function book(id, documents, checked) {
            const bills = await orm.call(MODEL, "ocost_book", [id, documents], { checked });
            if (bills.checks || bills.lines.length) {
                return bills;
            }
            notification.add(_t("A draft bill, to be checked and posted: %s", bills.name), {
                type: "success",
                buttons: [{ name: _t("Open"), onClick: () => open(bills.ids) }],
            });
            taken(documents);
            return bills;
        }
        /** Bills chosen elsewhere, put into Odoo's form of their payment. */
        async function show(id, lines) {
            Object.assign(chosen, { id, lines });
            await action.doAction(await orm.call(MODEL, "action_open_recon_st_line", [id]));
        }
        return { found, chosen, ask, taken, book, open, show };
    },
};
registry.category("services").add("ocost_bank", bankDocuments);

/** What the chosen payment was for, above Odoo's own form of it. */
export class OcostBankDocument extends Component {
    static template = "ocost_bank.Document";
    static props = {
        id: Number, // the payment's
        records: Array, // the payments on the page
        mount: Function, // puts another payment into the form
    };

    setup() {
        this.dialog = useService("dialog");
        this.bank = useService("ocost_bank");
        this.found = useState(this.bank.found);
        this.state = useState({ busy: false, matched: null });
        // Back on the page, a bill may have been posted meanwhile.
        onWillStart(() => this.ask(this.props.records));
        onWillUpdateProps(({ records, id }) => {
            this.ask(records.filter((r) => !(r.resId in this.bank.found)));
            for (const { resId, data } of records) {
                const told = this.bank.found[resId];
                if (data.is_reconciled && told) {
                    this.bank.found[resId] = null;
                    this.bank.taken(told.documents.map((d) => d.id));
                }
            }
            if (id !== this.props.id) {
                this.state.matched = null;
            }
        });
        onMounted(() => {
            const { id, lines } = this.bank.chosen;
            this.bank.chosen.id = null;
            if (id === this.props.id) {
                this.match(id, lines);
            }
        });
    }

    ask(records) {
        for (const { resId, data } of records) {
            if (!data.is_reconciled) {
                this.bank.ask(resId);
            }
        }
    }

    get record() {
        return this.props.records.find((r) => r.resId === this.props.id);
    }

    get told() {
        return this.found[this.props.id];
    }

    /** What it was for: one document, or several it surely paid together.
     * Else a person chooses in the dialog. */
    get offered() {
        const { documents, sure } = this.told;
        return documents.length === 1 || sure ? documents : [];
    }

    /** How far their bills are: `posted`, a `draft` among them, or not there. */
    get bill() {
        const bills = this.offered.map((d) => d.bill);
        return bills.every(Boolean) && (bills.find((b) => b !== "posted") || "posted");
    }

    compare() {
        this.dialog.add(OcostBankDialog, {
            payment: paymentOf(this.record),
            documents: this.told.documents,
            chosen: this.offered,
            book: (id, documents, opens) => this.put(id, documents, true, opens),
            // The next payment on the page Ocost has documents for.
            next: (id) => {
                const { records } = this.props;
                const at = records.findIndex((r) => r.resId === id);
                const after = [...records.slice(at + 1), ...records.slice(0, Math.max(at, 0))];
                const next = after.find(
                    (r) => !r.data.is_reconciled && this.bank.found[r.resId]?.documents.length
                );
                if (!next) {
                    return null;
                }
                const { documents, sure } = this.bank.found[next.resId];
                const chosen = documents.length === 1 || sure ? documents : [];
                return { payment: paymentOf(next), documents, chosen };
            },
        });
    }

    /** Posted bills go into Odoo's form of the payment, where a person
     * validates; the others wait to be posted. Whether they went. */
    async put(id, documents, checked, opens = false) {
        const bills = await this.bank.book(id, documents, checked);
        if (bills.checks) {
            this.compare();
            return false;
        }
        if (!bills.lines.length) {
            if (opens) {
                await this.bank.open(bills.ids);
            }
            return false;
        }
        await this.match(id, bills.lines);
        return true;
    }

    async match(id, lines) {
        if (id !== this.props.id) {
            await this.props.mount(id);
        }
        for (const line of lines) {
            await this.env.methods.actionAddNewAml(line);
        }
        this.state.matched = id;
    }

    async book() {
        this.state.busy = true;
        try {
            const ids = this.offered.map((d) => d.id);
            const opens = this.bill === "draft"; // Made before: seen by a person.
            await this.put(this.props.id, ids, opens, opens);
        } finally {
            this.state.busy = false;
        }
    }
}

// Not in `components`: other apps' controllers took their own copy of those.
patch(BankRecKanbanController.prototype, {
    get OcostBankDocument() {
        return OcostBankDocument;
    },
});
