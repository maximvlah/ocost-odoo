import { _t } from "@web/core/l10n/translation";

// Before anything is connected: what the search feels like, on made-up
// documents. No file, no company here is real.
const DOCUMENTS = [
    {
        name: "Wartungsvertrag_AW-118.pdf",
        kind: "contract",
        kind_name: _t("Contract"),
        line: "Aufzug West KG · 2024-03-03",
        record: "P00322",
        page: 2,
        text: "The yearly lift maintenance covers both lifts in building B.",
        about: "lift lifts elevator maintenance aufzug fahrstuhl wartung service",
    },
    {
        name: "Technikmappe_Haus_B.pdf",
        kind: "delivery_note",
        kind_name: _t("Delivery note"),
        line: "Seiltechnik West · 2025-12-20",
        record: "WH/IN/00871",
        page: 4,
        text: "Fahrstuhl: Ersatzteile geliefert und eingebaut.",
        about: "lift lifts elevator maintenance aufzug fahrstuhl wartung spare parts",
    },
    {
        name: "RE-0113.pdf",
        kind: "invoice",
        kind_name: _t("Invoice"),
        line: "Aufzug West KG · 2025-09-30 · 1,284.00 €",
        record: "BILL/2025/09/0113",
        page: 1,
        text: "Wartung Personenaufzug, III. Quartal",
        about: "lift elevator maintenance aufzug wartung",
    },
    {
        name: "Scan_Lieferschein_L-5520.jpg",
        kind: "delivery_note",
        kind_name: _t("Delivery note"),
        line: "Baustoff Keller GmbH · 2025-11-12",
        record: "WH/IN/01204",
        page: 1,
        text: "Cement 25 kg: 96 bags, 4 torn, taken back.",
        about: "cement zement bags säcke damaged beschädigt",
    },
    {
        name: "Mietvertrag_Lager_Nord.pdf",
        kind: "contract",
        kind_name: _t("Contract"),
        line: "Nordlager GmbH · 2023-07-01",
        record: "Nordlager GmbH",
        page: 7,
        text: "Der Vertrag kann mit einer Frist von sechs Monaten zum Quartalsende gekündigt werden.",
        about: "notice period warehouse lease rent kündigungsfrist miete lager",
    },
];

export function searchSamples(query, kind) {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const results = [];
    DOCUMENTS.forEach((sample, index) => {
        const text = sample.text.toLowerCase();
        const holds = words.filter((word) => text.includes(word));
        const means = words.some((word) => word.length > 2 && sample.about.includes(word));
        if ((!holds.length && !means) || (kind && sample.kind !== kind)) {
            return;
        }
        const parts = holds.length
            ? sample.text
                  .split(/(\s+)/)
                  .map((bit) => [bit, holds.some((word) => bit.toLowerCase().includes(word))])
            : [[sample.text, false]];
        results.push({
            ...sample,
            id: -1 - index,
            sample: true,
            words: Boolean(holds.length),
            passages: [{ page: sample.page, parts, meaning: !holds.length }],
            records: [{ name: sample.record }],
        });
    });
    return { results, offline: false };
}
