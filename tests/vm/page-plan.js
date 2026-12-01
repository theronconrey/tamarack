// SPDX-License-Identifier: GPL-3.0-or-later
//
// VM tests only: the Cockpit page's own logic for a guided change.
//   page-plan.js call KIND DEVICE...   -> the plan request, [method, signature, args]
//   page-plan.js review KIND           -> stdin {"plan": Plan props, "manager": Manager props}; the review
//   page-plan.js options TYPED NO_UPS  -> Execute's options
//   page-plan.js error NAME            -> what the page says, and the fix it offers
"use strict";
const S = require("/usr/share/cockpit/tamarack/status.js");
const [mode, ...args] = process.argv.slice(2);
const out = value => process.stdout.write(JSON.stringify(value) + "\n");

if (mode === "call") {
    const [kind, ...devices] = args;
    out(S.planCall(kind, devices));
} else if (mode === "options") {
    out(S.executeOptions(args[0], args[1] === "true"));
} else if (mode === "error") {
    out(S.planError({ name: args[0], message: "refused" }));
} else if (mode === "review") {
    let input = "";
    process.stdin.on("data", chunk => { input += chunk; });
    process.stdin.on("end", () => {
        const r = JSON.parse(input);
        out(S.planReview(args[0], r.plan, S.read(r.manager)));
    });
} else {
    process.stderr.write("unknown mode\n");
    process.exit(2);
}
