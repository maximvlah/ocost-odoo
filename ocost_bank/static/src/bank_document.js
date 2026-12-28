import { useBankReconciliation } from "@account_accountant/components/bank_reconciliation/bank_reconciliation_service";
import { BankRecStatementLine } from "@account_accountant/components/bank_reconciliation/statement_line/statement_line";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

import { OcostBankDialog } from "./bank_dialog";

import { Component, onWillStart, reactive, useState } from "@odoo/owl";

const MODEL = "account.bank.statement.line";

/** What Ocost has for the payments on the page, asked for all of them at once
 * and beside the page, which never waits for it. */
const bankDocuments = {
    dependencies: ["orm"],
    start(env, { orm }) {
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
        return { found, ask };
    },
};
registry.category("services").add("ocost_bank", bankDocuments);

export class OcostBankDocument extends Component {
    static template = "ocost_bank.Document";
    static props = { record: Object };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.dialog = useService("dialog");
        this.notification = useService("notification");
        this.bank = useService("ocost_bank");
        this.reconciliation = useBankReconciliation();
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

    /** The one it was, else none: several are chosen from in the dialog. */
    get one() {
        const { documents } = this.told;
        return documents.length === 1 && documents[0];
    }

    compare(compared) {
        this.dialog.add(OcostBankDialog, {
            record: this.props.record,
            documents: this.told.documents,
            compared,
            book: (document) => this.book(document, true),
        });
    }

    async book(document, checked = false) {
        this.state.busy = true;
        try {
            const bill = await this.orm.call(MODEL, "ocost_book", [this.id, document.id], {
                checked,
            });
            if (bill.checks) {
                this.compare(bill);
                return;
            }
            this.notification.add(_t("%s is on the payment, not posted yet.", bill.name), {
                type: "success",
                buttons: [{ name: _t("Open"), onClick: () => this.open(bill) }],
            });
            // The document is taken: another payment may have been offered it.
            for (const [id, told] of Object.entries(this.found)) {
                if (told?.documents.some((d) => d.id === document.id)) {
                    this.bank.ask(Number(id));
                }
            }
            await this.reconciliation.reloadRecords([this.props.record]);
            this.reconciliation.reloadChatter();
        } finally {
            this.state.busy = false;
        }
    }

    open(bill) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "account.move",
            res_id: bill.id,
            views: [[false, "form"]],
        });
    }
}

Object.assign(BankRecStatementLine.components, { OcostBankDocument });
