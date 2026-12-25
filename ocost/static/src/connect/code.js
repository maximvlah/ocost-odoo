import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

import { Component, onWillDestroy, useProps } from "@odoo/owl";

/** The code to compare in Ocost, and the wait for the yes there. */
export class OcostCode extends Component {
    static template = "ocost.Code";
    props = useProps(standardFieldProps);

    setup() {
        this.orm = useService("orm");
        this.timer = setInterval(() => this.poll(), 2500);
        onWillDestroy(() => clearInterval(this.timer));
    }

    get data() {
        return this.props.record.data;
    }

    async poll() {
        if (this.data.state !== "asking" || this.asking) {
            return;
        }
        this.asking = true;
        try {
            const state = await this.orm.silent.call("ocost.connection", "poll", [
                [this.props.record.resId],
            ]);
            if (state !== "asking") {
                await this.props.record.load();
            }
        } catch {
            // The next round asks again.
        } finally {
            this.asking = false;
        }
    }
}

registry.category("fields").add("ocost_code", {
    component: OcostCode,
    displayName: _t("Ocost: the code to compare"),
    supportedTypes: ["char"],
});
