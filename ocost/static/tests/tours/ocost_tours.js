import { registry } from "@web/core/registry";

const tours = registry.category("web_tour.tours");
const FIELD = ".o_ocost_field input";
const HIT = ".o_ocost_result";

const ask = (text) => ({ trigger: FIELD, run: `edit ${text}` });
const see = (trigger) => ({ trigger });
const press = (trigger) => ({ trigger, run: "click" });

tours.add("ocost_search", {
    steps: () => [
        ask("lift maintenance"),
        see(".o_ocost_count:contains(2 documents)"),
        see(`${HIT}.o_ocost_on:contains(Wartungsvertrag.pdf) mark.o_ocost_hit:contains(lift)`),
        see(".o_ocost_group[data-group=holds]:contains(Contains “lift maintenance”)"),
        see(`.o_ocost_group[data-group=similar] ${HIT}:contains(Technikmappe.pdf)`),
        press(".o_ocost_to_page:contains(p. 1)"),
        see("iframe.o_ocost_page[src*='page=1']"),
        press(`${HIT}:contains(Technikmappe.pdf)`),
        see(".o_ocost_preview b:contains(Technikmappe.pdf)"),
        press(".o_ocost_open:contains(Aufzug West KG)"),
        see(".o_form_view .o_breadcrumb:contains(Aufzug West KG)"),
        press(".o_back_button, .breadcrumb-item a:contains(Search)"),
        see(`${HIT}.o_ocost_on:contains(Technikmappe.pdf)`),
        ask("lift"),
        // A filter that fits nothing, taken off at its own word.
        press(".o_ocost_filter"),
        { trigger: ".o_ocost_filters input[name=gross_min]", run: "edit 500 && press Tab" },
        see(".o_ocost_chip:contains(500)"),
        see(".o_ocost_empty:contains(Nothing found)"),
        press(".o_ocost_chip .btn-close"),
        see(`${HIT}:contains(Wartungsvertrag.pdf) .o_ocost_why:contains(Says it as typed)`),
        ask("nothing like this"),
        see(".o_ocost_empty:contains(Nothing found)"),
    ],
});

tours.add("ocost_sentence", {
    steps: () => [
        ask("contracts over 500 in dollars"),
        see(".o_ocost_chip:contains(USD)"),
        see(".o_ocost_chip:contains(500)"),
        see(".o_ocost_kind:has(option[value=contract]:checked)"),
        see(`${HIT}:contains(Wartungsvertrag.pdf)`),
        see(`body:not(:has(${HIT}:contains(Technikmappe.pdf)))`),
        press(".o_ocost_chip:contains(USD) .btn-close"),
        see("body:not(:has(.o_ocost_chip:contains(USD)))"),
        see(`${HIT}:contains(Technikmappe.pdf)`),
        // A field it filled, emptied by hand, is no filter either.
        { trigger: ".o_ocost_kind", run: "select " },
        see(".o_ocost_kind:has(option[value='']:checked)"),
        // Another question is read anew.
        ask("lift maintenance"),
        see("body:not(:has(.o_ocost_chip))"),
        see(`${HIT}:contains(Wartungsvertrag.pdf)`),
    ],
});

tours.add("ocost_search_phone", {
    steps: () => [
        ask("lift maintenance"),
        see(`body:not(:has(.o_ocost_preview)) ${HIT}`),
        press(`${HIT}:contains(Technikmappe.pdf)`),
        see(`body:not(:has(${HIT})) .o_ocost_preview`),
        press(".o_ocost_back"),
        see(`${HIT}:contains(Technikmappe.pdf)`),
    ],
});

tours.add("ocost_palette", {
    steps: () => [
        see(FIELD), // the page is there: one that comes later closes the palette
        { trigger: ".o_main_navbar", run: "press ctrl+k" },
        see(".o_command_palette .o_command"),
        { trigger: ".o_command_palette_search input", run: "fill lift maintenance" },
        press(".o_command:contains(Search documents for)"),
        see(".o_ocost_command:contains(Wartungsvertrag.pdf) mark"),
        press(".o_ocost_command:contains(Wartungsvertrag.pdf)"),
        see(".o_form_view .o_breadcrumb:contains(Aufzug West KG)"),
    ],
});

tours.add("ocost_partner", {
    steps: () => [
        press("button[name=action_ocost_documents]"),
        see(`${HIT}:contains(Wartungsvertrag.pdf)`),
        ask("lift"),
        see(`${HIT} mark`),
    ],
});

tours.add("ocost_offline", {
    steps: () => [
        ask("Wartungs"),
        see(".o_ocost_offline"),
        see(`${HIT}:contains(Wartungsvertrag.pdf)`),
    ],
});

tours.add("ocost_samples", {
    steps: () => [
        see(".alert:contains(Sample documents)"),
        press(".o_ocost_example:contains(lift)"),
        see(`${HIT}:contains(Wartungsvertrag_AW-118.pdf) mark`),
        see(".o_ocost_group[data-group=similar] .o_ocost_why:contains(Means the same)"),
    ],
});

tours.add("ocost_connect", {
    steps: () => [
        press(".alert button:contains(Connect)"),
        press("button[name=action_connect]"),
        see(".o_ocost_code:contains(WDJB-MJHT)"),
        see("a.o_ocost_go[href*='/connect?code=WDJB-MJHT']"),
        see(".o_field_widget[name=business_name]:contains(Muster Handel GmbH)"),
        see(".o_field_widget[name=scope_ids] .o_data_row:contains(Contact)"),
        press("button[name=action_start]"),
        see("button[name=action_disconnect]"),
    ],
});

tours.add("ocost_sync", {
    steps: () => [
        see(".o_ocost_row:contains(Wartungsvertrag.pdf):contains(Aufzug West KG)"),
        see(".o_ocost_row:contains(Brief.pdf)"),
        press("button:contains(All files)"),
        see(".o_list_view .o_data_row:contains(Technikmappe.pdf)"),
    ],
});

tours.add("ocost_sync_asks", {
    steps: () => [
        see(".o_ocost_deletions:contains(1 of them wait here)"),
        press(".o_ocost_look button:contains(Seen)"),
        see("body:not(:has(.o_ocost_look))"),
        press(".o_ocost_keep"),
        see("body:not(:has(.o_ocost_deletions))"),
    ],
});
