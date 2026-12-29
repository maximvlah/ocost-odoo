import { registry } from "@web/core/registry";

const tours = registry.category("web_tour.tours");
const DIALOG = ".o_ocost_bank_dialog";
const PANEL = ".o_ocost_bank";
const see = (trigger) => ({ trigger });
// The document itself is there: booking moves its file, and a page still on
// its way would find none.
const read = see(`${DIALOG} .o_ocost_page:iframe .page`);
const press = (trigger) => ({ trigger, run: "click" });
const line = (text) => `.o_bank_rec_st_line:contains(${text})`;
const choose = (text) => [
    press(line(text)),
    see(`.o_bank_rec_selected_st_line:contains(${text})`),
];

tours.add("ocost_bank", {
    steps: () => [
        // One that fits: a draft bill in one click, and a person posts it.
        ...choose("KELLER"),
        see(`${PANEL} .o_ocost_said:contains(amount and date fit)`),
        press(`${PANEL} .o_ocost_book:contains(Create draft bill)`),
        see(".o_notification:contains(to be checked and posted)"),
        see(`${PANEL} .o_ocost_draft`),
        press(`${PANEL} .o_ocost_book:contains(Open draft bill)`),
        press(".o_form_view button[name=action_post]"),
        see(".o_form_view .o_arrow_button_current:contains(Posted)"),
        press(".breadcrumb-item.o_back_button a, .o_back_button"),
        // Posted, it goes into Odoo's own form, where the person validates.
        ...choose("KELLER"),
        press(`${PANEL} .o_ocost_book:contains(Match its bill)`),
        see(`${PANEL} .o_ocost_said:contains(then validate)`),
        see(".o_bank_rec_right_div td[field=name]:contains(20884), .o_bank_rec_right_div .o_bank_rec_lines_widget:contains(20884)"),
        press(".o_bank_rec_stats_buttons_aside_left button.btn-primary:contains(Validate)"),
        see(`${line("KELLER")} .fa-check, body:not(:has(${line("KELLER")}))`),
        // Several: a person compares them.
        ...choose("HOSTING"),
        see(`${PANEL} .o_ocost_said:contains(2 documents)`),
        press(`${PANEL} .o_ocost_choose`),
        see(`${DIALOG} .o_ocost_fitting:contains(3 of 3)`),
        press(`${DIALOG} .o_ocost_documents button:contains(H-1002)`),
        see(`${DIALOG} .o_ocost_check:contains(days earlier: 4)`),
        see(`${DIALOG} iframe[src*='viewer.html']`),
        // Both at once: more than was paid.
        press(`${DIALOG} .o_ocost_documents div:contains(H-1001) > input`),
        see(`${DIALOG} .o_ocost_check[data-fits=off]:contains(too little)`),
        press(`${DIALOG} .o_ocost_documents div:contains(H-1002) > input`),
        see(`${DIALOG} .o_ocost_fitting:contains(3 of 3)`),
        press(`${DIALOG} .modal-footer button:contains(Close)`),
        // None: found by its words, and put on another payment than this one.
        ...choose("Rent"),
        see(`${PANEL} .o_ocost_said:contains(No document found)`),
        press(`${PANEL} .o_ocost_choose`),
        see(`${DIALOG} .o_ocost_none`),
        { trigger: `${DIALOG} .o_ocost_owed input[type=search]`, run: "edit H-1001" },
        press(`${DIALOG} .o_ocost_documents button:contains(H-1001)`),
        see(`${DIALOG} .o_ocost_check[data-fits=off]:contains(too much)`),
        press(`${DIALOG} .o_ocost_other`),
        press(`${DIALOG} .o_ocost_payments button:first-child:contains(HOSTING)`),
        see(`${DIALOG} .o_ocost_payment:contains(HOSTING)`),
        read,
        press(`${DIALOG} .o_ocost_book:enabled:contains(Create draft bill)`),
        see(`body:not(:has(${DIALOG}))`),
        // What doesn't fit is said, and booked where a person says so.
        press(`${PANEL} .o_ocost_choose`),
        { trigger: `${DIALOG} .o_ocost_owed input[type=search]`, run: "edit H-1002" },
        press(`${DIALOG} .o_ocost_documents button:contains(H-1002)`),
        read,
        press(`${DIALOG} .o_ocost_book:enabled:contains(Book it anyway)`),
        see(`body:not(:has(${DIALOG}))`),
        see(".o_notification:contains(H-1002)"),
    ],
});

const row = (text) => `.o_ocost_row_of:contains(${text})`;
const both = [
    { trigger: ".o_ocost_field input", run: "edit scaffolding" },
    press(`${row("H-1001")} .o_ocost_pick`),
    press(`${row("H-1002")} .o_ocost_pick`),
    see(".o_ocost_picked:contains(2 documents chosen)"),
    press(".o_ocost_pay"),
    // The payment of just their sum is found by itself.
    see(`${DIALOG} .o_ocost_payment:contains(HOSTING)`),
];
tours.add("ocost_search_pays", {
    steps: () => [
        ...both,
        press(`${DIALOG} .o_ocost_book:enabled:contains(Create draft bill)`),
        see(`body:not(:has(${DIALOG}))`),
        see(".o_notification:contains(to be checked and posted)"),
        see("body:not(:has(.o_ocost_picked))"),
    ],
});
// Posted, they go into Odoo's own form of the payment.
tours.add("ocost_search_pays_posted", {
    steps: () => [
        ...both,
        press(`${DIALOG} .o_ocost_book:enabled:contains(Match its bill)`),
        see(`${PANEL} .o_ocost_said:contains(then validate)`),
        press(".o_bank_rec_stats_buttons_aside_left button.btn-primary:contains(Validate)"),
        see(`${line("HOSTING")} .fa-check, body:not(:has(${line("HOSTING")}))`),
    ],
});
