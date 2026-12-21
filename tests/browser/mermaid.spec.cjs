'use strict';
const {test, expect} = require('@playwright/test');

test('real isolated Mermaid bundle renders labels, keeps source and rejects custom config', async ({page, baseURL}) => {
  const errors = [], external = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin === baseURL || url.protocol === 'data:') return route.continue();
    external.push(url.origin);
    return route.abort();
  });
  await page.goto('/?case=success');
  await page.waitForFunction(() => document.getElementById('bootstrap-status')?.hidden);
  const source = 'flowchart LR\n A[시작] --> B[완료]';
  await page.evaluate(async source => {
    await BridgeFeatures.load('chat');
    const owner = document.createElement('div');
    owner.style.cssText = 'position:fixed;inset:0;z-index:99999;background:white';
    owner.append(BridgeMermaidCards.create(source, {owner, index:0, getSource:() => source}));
    document.body.append(owner);
  }, source);
  const card = page.locator('.mermaid-card');
  const image = card.locator('img');
  await expect(image).toBeVisible({timeout:15000});
  await expect(page.locator('iframe[src$="/mermaid-render-shell"]')).toHaveAttribute('sandbox', 'allow-scripts');
  const warnings = await page.frame({url:/\/mermaid-render-shell$/}).evaluate(async source =>
    (await mermaid.render('config-check', source)).warnings, source);
  expect(warnings).toEqual([]);
  const svg = await image.evaluate(async img => {
    await img.decode();
    if (!img.naturalWidth || !img.naturalHeight) throw Error('Empty diagram');
    return decodeURIComponent(img.src.slice(img.src.indexOf(',') + 1));
  });
  expect(svg).toContain('시작');
  expect(svg).toContain('완료');
  expect(svg).toContain('<path');
  expect(svg).not.toMatch(/<foreignObject|<script|\son\w+=/i);
  await card.locator('button[aria-pressed]').nth(1).click();
  await expect(card.locator('pre')).toBeVisible();
  await expect(card.locator('code')).toHaveText(source);
  await expect(image).toBeHidden();
  const result = await page.evaluate(async () => {
    const rejected = await BridgeMermaidRenderer.render('---\ntitle: ignored\n---\ngraph TD; A-->B')
      .then(() => false, () => true);
    const diagram = await BridgeMermaidRenderer.render('sequenceDiagram\n Alice->>Bob: Hello', {theme:'dark'});
    return {rejected, label:decodeURIComponent(diagram.url).includes('Hello')};
  });
  expect(result).toEqual({rejected:true, label:true});
  expect(external).toEqual([]);
  expect(errors).toEqual([]);
});
