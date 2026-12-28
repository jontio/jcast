// Tests for the extension's list of sites. Run with: deno test tests/js/
// The examples are shared with the receiver's tests (tests/test_units.py), so the two halves agree
// on what every address is called.
import "../../extension/content/sites.js";
import links from "../site_links.json" with { type: "json" };

const { keyOf } = globalThis.JCastSites;

Deno.test("sites: a page's address names its video the way the receiver expects", () => {
  const pages = links.filter((row) => row.phone);
  if (pages.length < 20) throw new Error("the shared examples are missing");
  for (const row of pages) {
    const got = keyOf(row.link);
    if (got !== row.key) throw new Error(`${row.link}: expected ${row.key}, got ${got}`);
  }
});

Deno.test("sites: only the sites' own pages count, and YouTube is not this file's business", () => {
  for (const link of ["https://www.youtube.com/watch?v=aqz-KE-bpKQ", "https://evil.example/https://vimeo.com/22439234",
                      "https://vimeo.com.evil.example/22439234", "https://notvimeo.com/22439234", "not an address", ""]) {
    if (keyOf(link) !== null) throw new Error(`${link} should not name a video`);
  }
});

Deno.test("sites: the tests' stand-in pages are read as the site they stand for, on this computer only", () => {
  const eq = (a, b) => { if (a !== b) throw new Error(`expected ${b}, got ${a}`); };
  eq(keyOf("http://127.0.0.1:4567/www.ted.com/talks/a_talk_about_tests"), "ted:a_talk_about_tests");
  eq(keyOf("http://localhost:4567/archive.org/details/Test_Film"), "archive:Test_Film");
  eq(keyOf("http://127.0.0.1:4567/watch?v=jcastTEST01"), null);
  eq(keyOf("http://192.168.1.20:4567/vimeo.com/22439234"), null);
});
