import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { Layout } from "@web/search/layout";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";

import { Component, onWillStart, onWillUnmount, useState } from "@odoo/owl";

const TONES = {
    done: "text-bg-success",
    todo: "text-bg-info",
    reading: "text-bg-info",
    filed: "text-bg-secondary", // in its folder, as it should be
    unread: "text-bg-warning",
    held: "text-bg-warning",
    gone: "text-bg-secondary",
};

/** What went over and where it landed. Nobody has to look here. */
export class OcostSync extends Component {
    static template = "ocost.Sync";
    static components = { Layout };
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.display = { controlPanel: {} };
        this.state = useState({ status: null });
        onWillStart(() => this.load());
        const timer = setInterval(() => this.load().catch(() => {}), 10000);
        onWillUnmount(() => clearInterval(timer));
    }

    async load() {
        this.state.status = await this.orm.silent.call("ocost.connection", "sync_status", []);
    }

    get headline() {
        const { state, state_name, problem, waiting } = this.state.status;
        if (state !== "on") {
            return { name: state_name, tone: "text-bg-warning" };
        }
        if (problem) {
            return { name: _t("Waiting"), tone: "text-bg-warning" };
        }
        return waiting
            ? { name: _t("%s on the way", waiting.toLocaleString()), tone: "text-bg-info" }
            : { name: _t("All in sync"), tone: "text-bg-success" };
    }

    get looked() {
        const seconds = this.state.status.looked;
        if (seconds === false || seconds === undefined) {
            return "";
        }
        return seconds < 90
            ? _t("last looked %s seconds ago", Math.max(0, Math.round(seconds)))
            : _t("last looked %s minutes ago", Math.round(seconds / 60).toLocaleString());
    }

    get left() {
        const { left, minutes } = this.state.status;
        if (!left) {
            return "";
        }
        const files = left.toLocaleString();
        if (minutes === null || minutes === false) {
            return _t("%s files left", files);
        }
        return minutes < 90
            ? _t("%s files left, about %s minutes at this pace", files, Math.max(minutes, 1))
            : _t(
                  "%s files left, about %s hours at this pace",
                  files,
                  Math.round(minutes / 60).toLocaleString()
              );
    }

    get percent() {
        const { there, total } = this.state.status;
        return total ? Math.round((there / total) * 100) : 0;
    }

    get deletions() {
        return _t(
            "Many files were deleted in Ocost at once. %s of them wait here, untouched.",
            this.state.status.deletions.toLocaleString()
        );
    }

    number(value) {
        return value.toLocaleString();
    }

    tone(row) {
        return TONES[row.state];
    }

    async pause() {
        await this.orm.call("ocost.connection", "action_pause", [[this.state.status.id]]);
        await this.load();
    }

    async open(row) {
        const action = await this.orm.call("ocost.file", "action_open", [[row.id]]);
        await this.action.doAction(action);
    }

    async answer(method) {
        await this.orm.call("ocost.connection", method, [[this.state.status.id]]);
        await this.load();
    }

    async seen(row) {
        await this.orm.call("ocost.file", "action_seen", [[row.id]]);
        await this.load();
    }

    settings() {
        this.action.doAction("ocost.action_settings");
    }

    all() {
        this.action.doAction("ocost.action_files");
    }
}

registry.category("actions").add("ocost.sync", OcostSync);
