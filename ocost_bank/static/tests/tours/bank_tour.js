import { registry } from "@web/core/registry";

const tours = registry.category("web_tour.tours");
const line = (text) => `.o_statement_line:contains(${text})`;
const DIALOG = ".o_ocost_bank_dialog";
const see = (trigger) => ({ trigger });
// The document itself is there: booking moves its file, and a page still on
// its way would find none.
const read = see(`${DIALOG} .o_ocost_page:iframe .page`);
const press = (trigger) => ({ trigger, run: "click" });

tours.add("ocost_bank", {
    steps: () => [
        // One that fits: a draft bill in one click.
        see(`${line("KELLER")} .o_ocost_said:contains(amount and date fit)`),
        press(`${line("KELLER")} .o_ocost_book:contains(Create draft bill)`),
        see(".o_notification:contains(not posted yet)"),
        // Several: a person compares them.
        see(`${line("HOSTING")} .o_ocost_said:contains(2 documents)`),
        press(`${line("HOSTING")} .o_ocost_choose`),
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
        see(`${line("Rent")} .o_ocost_said:contains(No document found)`),
        press(`${line("Rent")} .o_ocost_choose`),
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
        see(`${line("HOSTING")}:not(:has(.o_ocost_bank))`),
        // What doesn't fit is said, and booked where a person says so.
        press(`${line("Rent")} .o_ocost_choose`),
        { trigger: `${DIALOG} .o_ocost_owed input[type=search]`, run: "edit H-1002" },
        press(`${DIALOG} .o_ocost_documents button:contains(H-1002)`),
        read,
        press(`${DIALOG} .o_ocost_book:enabled:contains(Book it anyway)`),
        see(`body:not(:has(${DIALOG}))`),
        see(`${line("Rent")}:not(:has(.o_ocost_bank)):contains(H-1002)`),
    ],
});

const row = (text) => `.o_ocost_row_of:contains(${text})`;
tours.add("ocost_search_pays", {
    steps: () => [
        { trigger: ".o_ocost_field input", run: "edit scaffolding" },
        press(`${row("H-1001")} .o_ocost_pick`),
        press(`${row("H-1002")} .o_ocost_pick`),
        see(".o_ocost_picked:contains(2 documents chosen)"),
        press(".o_ocost_pay"),
        // The payment of just their sum is found by itself.
        see(`${DIALOG} .o_ocost_payment:contains(HOSTING)`),
        press(`${DIALOG} .o_ocost_book:enabled:contains(Match all of them)`),
        see(`body:not(:has(${DIALOG}))`),
        see(".o_notification:contains(not posted yet)"),
        see("body:not(:has(.o_ocost_picked))"),
    ],
});
