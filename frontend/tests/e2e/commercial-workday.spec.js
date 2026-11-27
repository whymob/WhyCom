const { test, expect } = require("@playwright/test");

test.beforeEach(async ({ page }) => {
  page.on("pageerror", (error) => console.error(`Browser error: ${error.message}`));
});

async function mockCommercialApi(page) {
  const today = new Date().toISOString().slice(0, 10);
  const lead = { id: "l1", description: "Renovação de licenças", client_name_raw: "Potencial cliente", owner_id: "u1", status: "em_qualificacao", estimated_value: 500, notes: "Confirmar quantidades", next_follow_up_date: today, next_follow_up_type: "follow_up", clarification_requested: false };
  const request = { ...lead, id: "l2", description: "Pedido sem data", next_follow_up_date: null, clarification_requested: true };
  const notes = { l1: [], l2: [], o1: [], p1: [] };
  const writes = [];
  await page.addInitScript(() => localStorage.setItem("whymob_token", "commercial-test"));
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.split("/api")[1];
    const method = route.request().method();
    const payload = method === "GET" ? null : route.request().postDataJSON();
    if (method !== "GET") writes.push({ path, payload });
    let data = [];
    if (path === "/auth/me") data = { id: "u1", role: "admin", name: "Ana" };
    if (path === "/users") data = [{ id: "u1", name: "Ana", active: true }];
    if (path === "/leads") {
      if (method === "POST") Object.assign(lead, payload);
      data = method === "GET" ? { items: [lead], total: 1, pages: 1, page: 1, page_size: 30 } : lead;
    }
    if (path === "/leads/l1") { Object.assign(lead, payload); data = lead; }
    if (path === "/workday") {
      const item = (record, kind = "lead") => ({ ...record, kind, kind_label: { lead: "Lead", opportunity: "Oportunidade", proposal: "Proposta" }[kind], title: record.description, client: record.client_name_raw, href: `/leads/${record.id}`, due_date: record.next_follow_up_date || "", value: record.estimated_value, notes_preview: notes[record.id]?.at(-1)?.text || record.notes });
      const scheduled = [lead, request].filter((record) => record.next_follow_up_date === today).map((record) => item(record));
      const requests = [lead, request].filter((record) => record.clarification_requested).map((record) => item(record));
      const opportunity = item({ ...lead, id: "o1", status: "aberta", description: "Oportunidade ativa" }, "opportunity");
      const proposal = item({ ...lead, id: "p1", status: "enviada", description: "Proposta ativa" }, "proposal");
      data = { summary: { overdue: 0, today: scheduled.length + 2, upcoming: 0, clarifications: requests.length }, sections: [{ key: "today", label: "Para hoje", items: [...scheduled, opportunity, proposal] }, { key: "clarifications", label: "Pedidos de esclarecimento", items: requests }] };
    }
    const noteRoute = path.match(/^\/commercial\/(lead|opportunity|proposal)\/(\w+)\/(notes|clarification)$/);
    if (noteRoute) {
      const [, , id, action] = noteRoute;
      const record = id === "l2" ? request : lead;
      if (action === "clarification") {
        if (record.clarification_requested !== payload.clarification_requested) {
          notes[id].push({ id: `n${notes[id].length}`, action: "clarification_changed", text: payload.clarification_requested ? "Pedido de esclarecimento marcado (Não → Sim)." : "Pedido de esclarecimento desmarcado (Sim → Não).", author_name: "Ana", source: "Lead · Renovação", created_at: new Date().toISOString() });
        }
        Object.assign(record, payload); data = payload;
      }
      else if (method === "POST") {
        data = { id: `n${notes[id].length}`, text: payload.text, author_name: "Ana", source: "Lead · Renovação", action: "note", created_at: new Date().toISOString() };
        notes[id].push(data);
      } else data = { items: [...notes[id]].reverse(), total: notes[id].length, page_size: 20, contexts: [{ source: "Notas gerais", text: record.notes }], can_write: true, clarification_requested: record.clarification_requested };
    }
    const followUp = path.match(/^\/workday\/lead\/(\w+)\/follow-up$/);
    if (followUp) {
      const record = followUp[1] === "l2" ? request : lead;
      record.next_follow_up_date = payload.next_follow_up_date;
      data = record;
    }
    await route.fulfill({ json: data });
  });
  return { lead, request, writes, today };
}

test("daily queue adds notes independently for leads, opportunities and proposals", async ({ page }) => {
  const { writes, lead, today } = await mockCommercialApi(page);
  await page.goto("/meu-dia");
  for (const key of ["lead-l1", "opportunity-o1", "proposal-p1"]) {
    const row = page.getByTestId("workday-today").getByTestId(`workday-${key}`);
    await row.getByRole("button", { name: "Notas / Adicionar registo" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Novo registo").fill(`Contacto ${key}`);
    await dialog.getByRole("button", { name: "Adicionar registo", exact: true }).click();
    await expect(dialog.getByText(`Contacto ${key}`, { exact: true })).toBeVisible();
    await expect(dialog.getByText(/Ana/)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(row.getByText(`Contacto ${key}`, { exact: true })).toBeVisible();
  }
  expect(lead.next_follow_up_date).toBe(today);
  expect(writes.filter((write) => write.path.includes("follow-up"))).toHaveLength(0);
});

test("clarification can be changed from the daily queue and filters update", async ({ page }) => {
  await mockCommercialApi(page);
  await page.goto("/meu-dia");
  const section = page.getByTestId("workday-clarifications");
  await expect(section.getByTestId("workday-lead-l2")).toBeVisible();
  await section.getByRole("button", { name: "Notas / Adicionar registo" }).click();
  await page.getByRole("dialog").getByRole("checkbox", { name: /Pedido de esclarecimento/ }).uncheck();
  await expect(page.getByRole("dialog").getByText("Pedido de esclarecimento desmarcado (Sim → Não).", { exact: true })).toBeVisible();
  await page.getByRole("dialog").getByRole("checkbox", { name: /Pedido de esclarecimento/ }).check();
  await expect(page.getByRole("dialog").getByText("Pedido de esclarecimento marcado (Não → Sim).", { exact: true })).toBeVisible();
  await page.getByRole("dialog").getByRole("checkbox", { name: /Pedido de esclarecimento/ }).uncheck();
  await expect(section.getByTestId("workday-lead-l2")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await page.getByLabel("Filtrar pedido de esclarecimento").selectOption("yes");
  await expect(page.getByTestId("workday-today").getByTestId("workday-lead-l1")).toHaveCount(0);
  await page.getByLabel("Filtrar pedido de esclarecimento").selectOption("no");
  await expect(page.getByTestId("workday-today").getByTestId("workday-lead-l1")).toBeVisible();
});

test("undated clarification request can be scheduled on mobile", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { today, request } = await mockCommercialApi(page);
  await page.goto("/meu-dia");
  const row = page.getByTestId("workday-clarifications").getByTestId("workday-lead-l2");
  await expect(row.getByRole("button", { name: "Concluir", exact: true })).toBeDisabled();
  await row.getByRole("button", { name: "Agendar", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.locator('input[type="date"]').fill(today);
  await dialog.getByRole("button", { name: "Agendar", exact: true }).click();
  await expect(dialog).not.toBeVisible();
  await expect(page.getByTestId("workday-today").getByTestId("workday-lead-l2")).toBeVisible();
  expect(request.next_follow_up_date).toBe(today);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("lead creation saves notes, follow-up and clarification fields", async ({ page }) => {
  const { writes } = await mockCommercialApi(page);
  await page.goto("/leads");
  await page.getByRole("button", { name: /Nov[ao] lead/i }).click();
  await page.getByTestId("lead-prospect-input").fill("Novo potencial cliente");
  await page.getByTestId("lead-description-input").fill("Pedido de solução");
  await page.getByTestId("lead-follow-up-date").fill("2026-12-10");
  await page.getByTestId("lead-notes").fill("Enviar opções");
  await page.getByRole("checkbox", { name: /Pedido de esclarecimento/ }).check();
  await page.getByTestId("lead-save-btn").click();
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(writes.find((write) => write.path === "/leads").payload).toMatchObject({ notes: "Enviar opções", next_follow_up_date: "2026-12-10", clarification_requested: true });
});

test("lead details save the new fields without erasing general notes", async ({ page }) => {
  const { writes } = await mockCommercialApi(page);
  await page.goto("/leads/l1");
  await expect(page.getByTestId("lead-notes")).toHaveValue("Confirmar quantidades");
  await page.getByTestId("lead-follow-up-date").fill("2026-12-15");
  await page.getByRole("button", { name: "Guardar", exact: true }).click();
  await expect(page.getByText("Lead atualizada.", { exact: true })).toBeVisible();
  expect(writes.find((write) => write.path === "/leads/l1").payload).toMatchObject({ notes: "Confirmar quantidades", next_follow_up_date: "2026-12-15" });
});
