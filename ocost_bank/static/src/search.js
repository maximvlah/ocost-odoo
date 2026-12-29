import { OcostSearch } from "@ocost/search/search";
import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";

import { OcostBankDialog } from "./bank_dialog";

/** On the search page: bills chosen from what was found, of one search or of
 * several, and the payment they were paid with. */
patch(OcostSearch.prototype, {
    setup() {
        super.setup();
        this.dialog = useService("dialog");
        this.bank = useService("ocost_bank");
        this.state.picked ??= [];
    },

    canPick(result) {
        return this.info.pays?.includes(result.kind);
    },

    isPicked(result) {
        return this.state.picked.some((r) => r.id === result.id);
    },

    pick(result) {
        const { picked } = this.state;
        this.state.picked = this.isPicked(result)
            ? picked.filter((r) => r.id !== result.id)
            : [...picked, result];
    },

    get pickedSaid() {
        const { length } = this.state.picked;
        return length === 1 ? _t("1 document chosen") : _t("%s documents chosen", length);
    },

    pay() {
        const documents = [...this.state.picked];
        this.dialog.add(OcostBankDialog, {
            payment: null,
            documents,
            chosen: documents,
            book: async (id, ids) => {
                const { lines } = await this.bank.book(id, ids, true);
                this.state.picked = [];
                if (lines.length) {
                    await this.bank.show(id, lines);
                } else {
                    this.search();
                }
            },
            next: () => null,
        });
    },
});
