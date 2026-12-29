import { previewUrl } from "@ocost/search/search";
import { Dialog } from "@web/core/dialog/dialog";
import { KeepLast } from "@web/core/utils/concurrency";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";

import { Component, onWillStart, useState } from "@odoo/owl";

const MODEL = "account.bank.statement.line";

/** A payment on the left, its documents on the right, and between them what
 * fits and what doesn't. Another of either is found by its words. */
export class OcostBankDialog extends Component {
    static template = "ocost_bank.Dialog";
    static components = { Dialog };
    static props = {
        payment: { type: [Object, { value: null }] }, // null: still to be found
        documents: Array, // what was found for it
        chosen: Array, // those of them it was for
        book: Function,
        next: Function,
        close: Function,
    };

    setup() {
        this.orm = useService("orm");
        this.ui = useService("ui");
        this.asked = { told: new KeepLast(), documents: new KeepLast(), payments: new KeepLast() };
        this.state = useState({
            ...this.fresh(this.props),
            query: "", // the documents'
            wanted: "", // the payments'
            payments: null, // other ones, once looked for
            busy: false,
        });
        this.look = useDebounced(() => this.lookForDocuments(), 300);
        this.lookPayments = useDebounced(() => this.lookForPayments(), 300);
        onWillStart(() => {
            this.compare();
        });
    }

    /** A payment, and what was found for it. */
    fresh({ payment, documents, chosen }) {
        return {
            payment,
            documents,
            found: documents,
            chosen: chosen.length ? [...chosen] : documents.slice(0, 1),
            told: null, // {checks, bill}: the chosen ones beside the payment
            problem: "",
        };
    }

    get ids() {
        return this.state.chosen.map((d) => d.id);
    }

    /** "3 of 4": the same, or different and still fitting. */
    get fitting() {
        return this.state.told.checks.filter((c) => c.fits !== "off").length;
    }

    get fits() {
        return !!this.state.told && this.fitting === this.state.told.checks.length;
    }

    /** The one looked at: the last chosen. */
    get shown() {
        return this.state.chosen.at(-1);
    }

    get preview() {
        return previewUrl(this.shown);
    }

    isChosen(document) {
        return this.ids.includes(document.id);
    }

    choose(document) {
        this.state.chosen = [document];
        this.compare();
    }

    /** One more bill the same payment was for, or one less. */
    toggle(document) {
        const { chosen } = this.state;
        this.state.chosen = this.isChosen(document)
            ? chosen.filter((d) => d.id !== document.id)
            : [...chosen, document];
        this.compare();
    }

    async compare() {
        Object.assign(this.state, { told: null, problem: "" });
        if (!this.state.payment) {
            return this.findPayment();
        }
        if (!this.ids.length) {
            this.asked.told.add(Promise.resolve());
            return;
        }
        try {
            this.state.told = await this.asked.told.add(
                this.orm.silent.call(MODEL, "ocost_compare", [this.state.payment.id, this.ids])
            );
        } catch (error) {
            this.state.problem = error.data?.message || error.message;
        }
    }

    async lookForDocuments() {
        const query = this.state.query.trim();
        this.state.documents = await this.asked.documents.add(
            query
                ? this.orm.silent.call(MODEL, "ocost_look", [this.state.payment.id, query])
                : Promise.resolve(this.state.found)
        );
    }

    /** The payment of just what the documents come to; one of several, or of
     * another amount, a person chooses. */
    async findPayment() {
        try {
            await this.lookForPayments();
            const same = this.state.payments.filter((payment) => payment.same);
            if (same.length === 1 && !this.state.wanted) {
                this.takePayment(same[0]);
            }
        } catch (error) {
            this.state.payments = [];
            this.state.problem = error.data?.message || error.message;
        }
    }

    async lookForPayments() {
        const { payment, told } = this.state;
        const ids = told || !payment ? this.ids : [];
        this.state.payments = await this.asked.payments.add(
            this.orm.silent.call(MODEL, "ocost_payments", [
                payment ? payment.id : [],
                this.state.wanted,
                ids,
            ])
        );
    }

    takePayment(payment) {
        Object.assign(this.state, { payment, payments: null, wanted: "" });
        this.compare();
    }

    async book(goOn) {
        this.state.busy = true;
        try {
            const { id } = this.state.payment;
            const matched = await this.props.book(id, this.ids, this.state.told.bill === "draft");
            // On the payment, it waits in Odoo's own form for a person to validate.
            const next = goOn && !matched && this.props.next(id);
            if (!next) {
                this.props.close();
                return;
            }
            Object.assign(this.state, this.fresh(next), { query: "", payments: null, wanted: "" });
            this.compare();
        } finally {
            this.state.busy = false;
        }
    }
}
