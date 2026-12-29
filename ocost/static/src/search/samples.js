import { _t } from "@web/core/l10n/translation";

// Before anything is connected: what the search feels like, on made-up
// documents. No file, no company here is real.
const DOCUMENTS = [
    {
        name: "Wartungsvertrag_AW-118.pdf",
        kind: "contract",
        kind_name: _t("Contract"),
        title: "Aufzug West KG",
        number: "AW-118",
        on: "2024-03-03",
        record: "P00322",
        page: 2,
        text: "The yearly lift maintenance covers both lifts in building B.",
        about: "lift lifts elevator maintenance aufzug fahrstuhl wartung service",
    },
    {
        name: "Technikmappe_Haus_B.pdf",
        kind: "delivery_note",
        kind_name: _t("Delivery note"),
        title: "Seiltechnik West",
        number: "",
        on: "2025-12-20",
        record: "WH/IN/00871",
        page: 4,
        text: "Fahrstuhl: Ersatzteile geliefert und eingebaut.",
        about: "lift lifts elevator maintenance aufzug fahrstuhl wartung spare parts",
    },
    {
        name: "RE-0113.pdf",
        kind: "invoice",
        kind_name: _t("Invoice"),
        title: "Aufzug West KG",
        amount: "1,284.00 €",
        number: "2025-0113",
        on: "2025-09-30",
        record: "BILL/2025/09/0113",
        page: 1,
        text: "Wartung Personenaufzug, III. Quartal",
        about: "lift elevator maintenance aufzug wartung",
    },
    {
        name: "Scan_Lieferschein_L-5520.jpg",
        kind: "delivery_note",
        kind_name: _t("Delivery note"),
        title: "Baustoff Keller GmbH",
        number: "L-5520",
        on: "2025-11-12",
        record: "WH/IN/01204",
        page: 1,
        text: "Cement 25 kg: 96 bags, 4 torn, taken back.",
        about: "cement zement bags säcke damaged beschädigt",
    },
    {
        name: "Mietvertrag_Lager_Nord.pdf",
        kind: "contract",
        kind_name: _t("Contract"),
        title: "Nordlager GmbH",
        number: "",
        on: "2023-07-01",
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
            group: holds.length ? "holds" : "similar",
            why: holds.length ? _t("Says it as typed") : _t("Means the same"),
            about: [`${sample.kind_name} ${sample.number}`.trim(), sample.record, sample.name]
                .filter((said, at, all) => said !== sample.title && all.indexOf(said) === at)
                .join(" · "),
            passages: [{ page: sample.page, parts }],
            records: [{ name: sample.record }],
        });
    });
    results.sort((a, b) => a.group.localeCompare(b.group));
    return { results, words: query.trim(), offline: false };
}
