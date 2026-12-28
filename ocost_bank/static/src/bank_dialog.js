import { previewUrl } from "@ocost/search/search";
import { Dialog } from "@web/core/dialog/dialog";
import { KeepLast } from "@web/core/utils/concurrency";
import { useAutofocus, useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { formatDate } from "@web/core/l10n/dates";
import { formatMonetary } from "@web/views/fields/formatters";

import { Component, onWillStart, useState } from "@odoo/owl";

const BILLS = ["invoice", "invoice_correction", "credit_note"];

/** A payment beside a document: what fits, what doesn't, and the document
 * itself. Another is found by its words. */
export class OcostBankDialog extends Component {
    static template = "ocost_bank.Dialog";
    static components = { Dialog };
    static props = {
        record: Object,
        documents: Array,
        compared: { type: Object, optional: true },
        book: Function,
        close: Function,
    };

    setup() {
        this.orm = useService("orm");
        this.ui = useService("ui");
        this.asked = new KeepLast();
        this.found = new KeepLast();
        this.state = useState({
            query: "",
            documents: this.props.documents,
            chosen: null,
            told: null, // {checks, bill}: the chosen one beside the payment
            problem: "",
            busy: false,
        });
        this.search = useDebounced(() => this.look(), 300);
        if (!this.props.documents.length) {
            useAutofocus({ refName: "query" });
        }
        onWillStart(() => {
            const [first] = this.props.documents;
            if (first) {
                this.choose(first, this.props.compared);
            }
        });
    }

    get line() {
        const { amount, currency_id, date, partner_id, partner_name, payment_ref } =
            this.props.record.data;
        return {
            amount: formatMonetary(amount, { currencyId: currency_id.id }),
            date: formatDate(date),
            name: partner_id?.display_name || partner_name || "",
            text: payment_ref,
        };
    }

    /** "3 of 4": the same, or different and still fitting. */
    get fitting() {
        return this.state.told.checks.filter((c) => c.fits !== "off").length;
    }

    get fits() {
        return !!this.state.told && this.fitting === this.state.told.checks.length;
    }

    get preview() {
        return previewUrl(this.state.chosen);
    }

    async choose(document, told = null) {
        Object.assign(this.state, { chosen: document, told, problem: "" });
        if (told) {
            return;
        }
        try {
            this.state.told = await this.asked.add(
                this.orm.silent.call("account.bank.statement.line", "ocost_compare", [
                    this.props.record.resId,
                    document.id,
                ])
            );
        } catch (error) {
            this.state.problem = error.data?.message || error.message;
        }
    }

    async look() {
        const query = this.state.query.trim();
        if (!query) {
            this.state.documents = this.props.documents;
            return;
        }
        const { results } = await this.found.add(
            this.orm.silent.call("ocost.connection", "search_documents", [query], { read: true })
        );
        this.state.documents = results.filter((d) => BILLS.includes(d.kind));
    }

    async book() {
        this.state.busy = true;
        try {
            await this.props.book(this.state.chosen);
            this.props.close();
        } finally {
            this.state.busy = false;
        }
    }
}
