import { Dropdown } from "@web/core/dropdown/dropdown";
import { _t } from "@web/core/l10n/translation";
import { RecordSelector } from "@web/core/record_selectors/record_selector";
import { registry } from "@web/core/registry";
import { user } from "@web/core/user";
import { KeepLast } from "@web/core/utils/concurrency";
import { useAutofocus, useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { useLayoutEffect } from "@web/owl2/utils";
import { useSetupAction } from "@web/search/action_hook";
import { Layout } from "@web/search/layout";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";

import { searchSamples } from "./samples";

import { Component, onWillStart, proxy, signal, useProps } from "@odoo/owl";

const SAMPLES = [_t("lift maintenance"), _t("cement"), _t("notice period")];
const SENTENCES = [
    _t("Invoices over 500 euros"),
    _t("Unpaid invoices from last month"),
    _t("Contracts from this year"),
];
// The filters beside kind, partner and date, grouped as Ocost's Files has them.
const FILTERS = [
    {
        name: _t("Money"),
        fields: [
            { name: _t("Amount"), from: "gross_min", to: "gross_max", type: "number" },
            { name: _t("Currency"), choose: "currency" },
            { name: _t("Due"), from: "due_since", to: "due_until", type: "date" },
            { name: _t("Paid"), choose: "status" },
            { name: _t("Bank booking"), choose: "bank" },
            { name: _t("Paid by"), choose: "paid_by" },
            { name: _t("Discount to take"), check: "discount" },
        ],
    },
    {
        name: _t("Buying"),
        fields: [
            { name: _t("Direction"), choose: "direction" },
            { name: _t("Category"), choose: "category" },
            { name: _t("Project"), choose: "project" },
            { name: _t("Site"), choose: "site" },
            { name: _t("Sender's country"), choose: "country" },
            { name: _t("Contract ends"), from: "ends_since", to: "ends_until", type: "date" },
        ],
    },
    {
        name: _t("Accounting"),
        fields: [
            { name: _t("Card or IBAN ending in"), digits: "account" },
            { name: _t("VAT"), choose: "vat" },
            { name: _t("Cost center"), choose: "cost_center" },
            { name: _t("Missing"), choose: "missing" },
        ],
    },
    {
        name: _t("File"),
        fields: [
            { name: _t("Format"), choose: "format" },
            { name: _t("How it came"), choose: "origin" },
            { name: _t("Uploaded by"), choose: "uploader" },
        ],
    },
];
const MOST = 40; // what one search brings, and "Show more" once again
const DEEPEST = 250; // the server's last

/** The file as its page shows it: a PDF opens at the page, its words marked. */
export function previewUrl(result, page) {
    const file = `/web/content/${result.id}`;
    if (result.mimetype !== "application/pdf") {
        return file;
    }
    const hash = new URLSearchParams({
        page: page || result.passages[0]?.page || 1,
        zoom: "page-width",
    });
    const marked = new Set(
        result.passages.flatMap((p) => p.parts.filter(([, on]) => on).map(([text]) => text))
    );
    if (marked.size) {
        hash.set("search", [...marked].join(" "));
    }
    return `/web/static/lib/pdfjs/web/viewer.html?file=${encodeURIComponent(file)}#${hash}`;
}

/** Beside why it is a match: how good a one, a step from 0 to 1. */
export function fit({ score }) {
    return score ? _t("Match, from 0 to 1: %s", score.toFixed(2)) : "";
}

export class OcostSearch extends Component {
    static template = "ocost.Search";
    static components = { Dropdown, Layout, RecordSelector };
    props = useProps(standardActionServiceProps);
    queryRef = signal.ref();
    listRef = signal.ref();

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.ui = useService("ui");
        this.keepLast = new KeepLast();
        this.display = { controlPanel: { actions: true } };
        useAutofocus({ ref: this.queryRef });
        // The document the arrow keys chose stays in sight.
        useLayoutEffect(
            () => {
                const chosen = this.listRef()?.querySelector("[aria-current=true]");
                chosen?.scrollIntoView({ block: "nearest" });
            },
            () => [this.state.selected]
        );
        const context = this.props.action.context || {};
        const [partnerId, partnerName] = context.ocost_partner || [];
        this.state = proxy({
            query: context.ocost_query || "",
            kind: "",
            partnerId: partnerId || false,
            partnerName: partnerName || "",
            since: "",
            until: "",
            more: {}, // the further filters: {gross_min: "500"}
            choices: {}, // Ocost's projects, sites, …, once they are here
            results: [],
            words: "", // of the question, what was looked for
            without: [], // nothing fits: what is found without a part of it
            events: [], // the fairs asked for
            most: MOST,
            selected: null,
            page: null, // the page pressed, else the best one
            open: false, // the document over the list, on a phone
            offline: false,
            filled: {}, // what the question says itself, in the fields above
            chips: [], // and what has no field
            off: [], // of these, what was taken off
            loading: false,
            asked: false,
            failed: false,
            ...(this.props.state?.search || {}),
        });
        useSetupAction({ getLocalState: () => ({ search: { ...this.state, loading: false } }) });
        this.searchSoon = useDebounced(() => this.search(), 400);
        onWillStart(async () => {
            this.info = await this.orm.call("ocost.connection", "search_info", []);
            this.examples = this.info.connected ? SENTENCES : SAMPLES;
            if (this.info.connected) {
                // Not waited for: a filter without values isn't there yet.
                this.orm.silent.call("ocost.connection", "search_choices", []).then(
                    (choices) => (this.state.choices = choices),
                    () => {}
                );
            }
            if (!this.state.asked && (this.state.query || this.state.partnerId)) {
                this.search();
            }
        });
    }

    get count() {
        const found = this.state.results.length;
        if (found >= this.state.most) {
            return _t("The first %s documents", found);
        }
        return found === 1 ? _t("1 document") : _t("%s documents", found);
    }

    fit(result) {
        return fit(result);
    }

    /** What was found under what it is, in the order of Ocost's Files: what
     * fits, what has the words, each fair with what belongs to it, and what
     * says something like them. */
    get sections() {
        const { results, words, events } = this.state;
        const of = (group) => results.filter((r) => r.group === group);
        const [fits, holds, similar] = ["fits", "holds", "similar"].map(of);
        const alone = fits.length === results.length && !events.length;
        return [
            { group: "fits", name: alone ? "" : _t("Fits"), results: fits },
            { group: "holds", name: _t("Contains “%s”", words), results: holds },
            ...events.map((event) => ({
                group: "fair",
                name: event.name,
                note: [
                    event.about,
                    event.project && _t("in the project %s", event.project),
                    event.belongs.length && _t("probably belongs to it:"),
                ]
                    .filter(Boolean)
                    .join(" · "),
                results: event.belongs,
            })),
            {
                group: "similar",
                name: _t("Similar in meaning"),
                note:
                    similar.length === results.length
                        ? _t("nothing says exactly this")
                        : _t("other words, same subject"),
                results: similar,
            },
        ]
            .map((section, key) => ({ ...section, key }))
            .filter((section) => section.results.length || section.group === "fair");
    }

    /** Every document on the page, in its order. */
    get rows() {
        return this.sections.flatMap((section) => section.results);
    }

    get hasMore() {
        const { results, most } = this.state;
        return this.info.connected && results.length >= most && most < DEEPEST;
    }

    showMore() {
        this.state.most += MOST;
        return this.search(true);
    }

    get selected() {
        return this.rows.find((r) => r.id === this.state.selected);
    }

    /** A field's value: the person's own, else what their question says. */
    value(field) {
        return this.state[field] || this.state.filled[field] || "";
    }

    get dates() {
        const [since, until] = [this.value("since"), this.value("until")];
        return since || until ? `${since || "…"} – ${until || "…"}` : _t("Date");
    }

    get isImage() {
        return this.selected?.mimetype?.startsWith("image/");
    }

    get isShown() {
        return this.isImage || this.selected?.mimetype === "application/pdf";
    }

    get previewUrl() {
        return previewUrl(this.selected, this.state.page);
    }

    async search(further = false) {
        if (!further) {
            this.state.most = MOST;
        }
        const { query, kind, partnerId, since, until, off, more } = this.state;
        const filtered = kind || partnerId || since || until || this.filters;
        if (query.trim().length < 2 && !(filtered && this.info.connected)) {
            this.keepLast.add(Promise.resolve());
            Object.assign(this.state, { results: [], events: [], selected: null, asked: false, filled: {}, chips: [] });
            return;
        }
        this.state.loading = true;
        this.state.failed = false;
        try {
            const found = await this.keepLast.add(
                this.info.connected
                    ? this.orm.silent.call("ocost.connection", "search_documents", [query], {
                          kind: kind || false,
                          partner_id: partnerId || false,
                          since: since || false,
                          until: until || false,
                          shown: this.state.most,
                          read: true,
                          off: [...off],
                          more: { ...more },
                          context: user.context,
                      })
                    : Promise.resolve(searchSamples(query, kind))
            );
            Object.assign(this.state, {
                filled: {},
                chips: [],
                words: "",
                without: [],
                events: [],
                ...found,
                asked: true,
                loading: false,
                open: false,
                page: null,
            });
            if (!further) {
                this.state.selected = this.rows[0]?.id ?? null;
            }
        } catch {
            Object.assign(this.state, { loading: false, failed: true, results: [], events: [] });
        }
    }

    onInput(ev) {
        Object.assign(this.state, { query: ev.target.value, off: [] });
        this.searchSoon();
    }

    onKeydown(ev) {
        const step = { ArrowDown: 1, ArrowUp: -1 }[ev.key];
        if (step) {
            ev.preventDefault();
            const order = this.rows.map((r) => r.id);
            const at = order.indexOf(this.state.selected) + step;
            this.state.selected = order[Math.min(Math.max(at, 0), order.length - 1)] ?? null;
            this.state.page = null;
        } else if (ev.key === "Enter" && !this.ui.isSmall && this.selected) {
            this.openRecord(this.selected.records[0]);
        }
    }

    set(field, value) {
        const days = ["since", "until"];
        if (days.includes(field)) {
            // The other day of what the question says stays with it.
            days.forEach((day) => (this.state[day] = this.value(day)));
        }
        this.state[field] = value;
        const part = { kind: "kind", partnerId: "party", since: "issued", until: "issued" }[field];
        const empty = days.includes(field) ? !this.state.since && !this.state.until : !value;
        if (part && empty) {
            this.state.off.push(part);
        }
        this.search();
    }

    /** How many of the further filters are set. */
    get filters() {
        return FILTERS.flatMap((group) => group.fields).filter((field) =>
            [field.from, field.to, field.choose, field.check, field.digits].some((key) => this.state.more[key])
        ).length;
    }

    /** Between fields Tab and the arrows do what they always do, where a menu
     * would take them for its own. */
    get keys() {
        const taken = ["tab", "shift+tab", "arrowdown", "arrowup", "home", "end"];
        return { hotkeys: Object.fromEntries(taken.map((key) => [key, false])) };
    }

    /** The filters that have something to choose. */
    get groups() {
        return FILTERS.map((group) => ({
            ...group,
            fields: group.fields.filter((field) => !field.choose || this.choices(field.choose).length),
        }));
    }

    choices(name) {
        return this.info.choices[name] || this.state.choices[name] || [];
    }

    /** A chip's words; of what only has a name in Ocost, that name. */
    says(chip) {
        const [, name] = this.choices(chip.field).find(([id]) => id === chip.text) || [];
        return name || chip.text;
    }

    narrow(key, value) {
        this.state.more[key] = value;
        this.search();
    }

    clear() {
        this.state.more = {};
        this.search();
    }

    saysWithout({ text, count }) {
        return _t("Without “%(part)s”: %(count)s", { part: text, count });
    }

    leavesOut(chip) {
        return _t("Leave out %s", this.says(chip));
    }

    /** What the question said, or a filter set here, is none any more. */
    leaveOut({ field, keys }) {
        if (keys) {
            keys.forEach((key) => delete this.state.more[key]);
        } else {
            this.state.off.push(field);
        }
        this.search();
    }

    example(text) {
        this.state.off = [];
        this.set("query", text.toString());
    }

    select(result) {
        Object.assign(this.state, { selected: result.id, page: null, open: true });
    }

    openRecord(record) {
        if (record?.model) {
            this.action.doAction({
                type: "ir.actions.act_window",
                res_model: record.model,
                res_id: record.id,
                views: [[false, "form"]],
            });
        }
    }

    /** "Open BILL/2026/11/0042"; a record named as its file says no more. */
    opens(result) {
        const { name } = result.records[0];
        return name === result.name ? _t("Open") : _t("Open %s", name);
    }

    connect() {
        this.action.doAction("ocost.action_settings");
    }
}

registry.category("actions").add("ocost.search", OcostSearch);
