import { BankRecStatementLine } from "@account_accountant/components/bank_reconciliation/statement_line/statement_line";
import { formatDate } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatMonetary } from "@web/views/fields/formatters";

import { OcostBankDialog } from "./bank_dialog";

import { Component, onWillStart, reactive, useState } from "@odoo/owl";

const MODEL = "account.bank.statement.line";

/** A payment on the page, as the dialog shows it and the server tells others. */
function paymentOf({ resId, data }) {
    return {
        id: resId,
        amount: formatMonetary(data.amount, { currencyId: data.currency_id.id }),
        date: formatDate(data.date),
        name: data.partner_id?.display_name || data.partner_name || "",
        text: data.payment_ref || "",
    };
}

/** What Ocost has for the payments on the page, asked for all of them at once
 * and beside the page, which never waits for it. */
const bankDocuments = {
    dependencies: ["orm", "action", "bankReconciliation", "notification"],
    start(env, { orm, action, bankReconciliation, notification }) {
        const found = reactive({});
        let waiting = new Set();
        async function answer() {
            const ids = [...waiting];
            waiting = new Set();
            const told = await orm.silent.call(MODEL, "ocost_documents", [ids]);
            for (const id of ids) {
                found[id] = told[id];
            }
        }
        function ask(id) {
            if (!waiting.size) {
                setTimeout(answer);
            }
            waiting.add(id);
        }
        function open(ids) {
            action.doAction({
                type: "ir.actions.act_window",
                res_model: "account.move",
                views: ids.length > 1 ? [[false, "list"], [false, "form"]] : [[false, "form"]],
                ...(ids.length > 1 ? { domain: [["id", "in", ids]] } : { res_id: ids[0] }),
            });
        }
        /** Puts documents on a payment: true, or the checks that a person has
         * to see first. It outlives the payment's row, which goes with it. */
        async function book(id, documents, records, checked) {
            const bills = await orm.call(MODEL, "ocost_book", [id, documents], { checked });
            if (bills.checks) {
                return bills;
            }
            notification.add(_t("On the payment, not posted yet: %s", bills.name), {
                type: "success",
                buttons: [{ name: _t("Open"), onClick: () => open(bills.ids) }],
            });
            // The documents are taken: another payment may have been offered them.
            for (const [other, told] of Object.entries(found)) {
                if (told?.documents.some((d) => documents.includes(d.id))) {
                    ask(Number(other));
                }
            }
            await bankReconciliation.reloadRecords(records.filter((r) => r.resId === id));
            bankReconciliation.reloadChatter();
            return true;
        }
        return { found, ask, book };
    },
};
registry.category("services").add("ocost_bank", bankDocuments);

export class OcostBankDocument extends Component {
    static template = "ocost_bank.Document";
    static props = { record: Object };

    setup() {
        this.dialog = useService("dialog");
        this.bank = useService("ocost_bank");
        this.found = useState(this.bank.found);
        this.state = useState({ busy: false });
        onWillStart(() => {
            this.bank.ask(this.id);
        });
    }

    get id() {
        return this.props.record.resId;
    }

    get told() {
        return this.found[this.id];
    }

    /** What it was for: one document, or several it surely paid together.
     * Else a person chooses in the dialog. */
    get offered() {
        const { documents, sure } = this.told;
        return documents.length === 1 || sure ? documents : [];
    }

    compare() {
        const { record } = this.props;
        const { bank } = this;
        const records = [...this.env.model.root.records];
        this.dialog.add(OcostBankDialog, {
            payment: paymentOf(record),
            documents: this.told.documents,
            chosen: this.offered,
            book: (id, documents) => bank.book(id, documents, records, true),
            // The next payment on the page Ocost has documents for.
            next: (id) => {
                const at = records.findIndex((r) => r.resId === id);
                const after = [...records.slice(at + 1), ...records.slice(0, Math.max(at, 0))];
                const next = after.find(
                    (r) => !r.data.is_reconciled && bank.found[r.resId]?.documents.length
                );
                if (!next) {
                    return null;
                }
                const { documents, sure } = bank.found[next.resId];
                const chosen = documents.length === 1 || sure ? documents : [];
                return { payment: paymentOf(next), documents, chosen };
            },
        });
    }

    async book() {
        this.state.busy = true;
        try {
            const ids = this.offered.map((d) => d.id);
            if ((await this.bank.book(this.id, ids, [this.props.record], false)) !== true) {
                this.compare();
            }
        } finally {
            this.state.busy = false;
        }
    }
}

Object.assign(BankRecStatementLine.components, { OcostBankDocument });
