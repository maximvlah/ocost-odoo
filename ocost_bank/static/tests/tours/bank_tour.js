import { registry } from "@web/core/registry";

const tours = registry.category("web_tour.tours");
const line = (text) => `.o_statement_line:contains(${text})`;
const DIALOG = ".o_ocost_bank_dialog";

tours.add("ocost_bank", {
    steps: () => [
        // One that fits: a draft bill in one click.
        { trigger: `${line("KELLER")} .o_ocost_said:contains(amount and date fit)` },
        { trigger: `${line("KELLER")} .o_ocost_book:contains(Create draft bill)`, run: "click" },
        { trigger: ".o_notification:contains(not posted yet)" },
        // Several: a person compares them.
        { trigger: `${line("HOSTING")} .o_ocost_said:contains(2 documents)` },
        { trigger: `${line("HOSTING")} .o_ocost_choose`, run: "click" },
        { trigger: `${DIALOG} .o_ocost_fitting:contains(3 of 3)` },
        { trigger: `${DIALOG} .list-group-item:contains(H-1002)`, run: "click" },
        { trigger: `${DIALOG} .o_ocost_checks tr:contains(days earlier: 4)` },
        { trigger: `${DIALOG} iframe[src*='viewer.html']` },
        { trigger: `${DIALOG} .modal-footer button:contains(Close)`, run: "click" },
        // None: found by its words, what doesn't fit is said, and booked.
        { trigger: `${line("Rent")} .o_ocost_said:contains(No document found)` },
        { trigger: `${line("Rent")} .o_ocost_choose`, run: "click" },
        { trigger: `${DIALOG} .o_ocost_none` },
        { trigger: `${DIALOG} input[type=search]`, run: "edit H-1001" },
        { trigger: `${DIALOG} .list-group-item:contains(H-1001)`, run: "click" },
        { trigger: `${DIALOG} .o_ocost_checks tr[data-fits=off]:contains(too much)` },
        { trigger: `${DIALOG} .o_ocost_book:enabled:contains(Book it anyway)`, run: "click" },
        { trigger: `body:not(:has(${DIALOG}))` },
        { trigger: `${line("Rent")}:not(:has(.o_ocost_bank)):contains(H-1001)` },
    ],
});
