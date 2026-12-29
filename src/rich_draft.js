(body, {action, html, expectedNodes, text, marker, image, index}) => {
  const doc = body.ownerDocument;
  const view = doc.defaultView;
  const selection = view.getSelection();

  function select(range) {
    body.focus();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function selectMarker(value) {
    const walker = doc.createTreeWalker(body, view.NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      const start = node.data.indexOf(value);
      if (start === -1) continue;
      const range = doc.createRange();
      range.setStart(node, start);
      range.setEnd(node, start + value.length);
      select(range);
      return true;
    }
    return false;
  }

  function paste(clipboard) {
    return body.dispatchEvent(new view.ClipboardEvent('paste', {
      clipboardData: clipboard, bubbles: true, cancelable: true, composed: true
    }));
  }

  function renderedImage(image) {
    // Outlook keeps the stored attachment in the editor DOM and renders a
    // separate image in the same wrapper's shadow tree for its resize UI.
    const shadow = image.parentElement?.shadowRoot;
    if (shadow) {
      const visible = [...shadow.querySelectorAll('img')].find(candidate => candidate.src === image.src);
      if (visible) return visible;
    }
    return image;
  }

  if (action === 'write') {
    const range = doc.createRange();
    range.selectNodeContents(body);
    select(range);
    doc.execCommand('delete');
    const clipboard = new view.DataTransfer();
    clipboard.setData('text/html', html);
    clipboard.setData('text/plain', text);
    const before = body.innerHTML;
    if (paste(clipboard) && body.innerHTML === before) {
      try {
        doc.execCommand('insertHTML', false, html);
      } catch (error) {
        if (error.name !== 'TypeError') throw error;
        return false;
      }
    }
    return true;
  }

  if (action === 'select-marker') return selectMarker(marker);

  if (action === 'image') {
    if (!selectMarker(marker)) return false;
    const data = view.Uint8Array.from(view.atob(image.data), character => character.charCodeAt(0));
    const clipboard = new view.DataTransfer();
    clipboard.items.add(new view.File([data], image.name, {type: image.mime}));
    paste(clipboard);
    return true;
  }

  if (action === 'remove-marker') {
    if (selectMarker(marker)) doc.execCommand('delete');
    return;
  }

  if (action === 'image-style') {
    const target = body.querySelectorAll('img')[index];
    if (!target) return;
    // Outlook's temporary image node can have explicit 0px dimensions.
    // Restore sizing after its upload has produced a decoded image.
    for (const dimension of ['width', 'height']) {
      if (target.style[dimension] === '0px') target.style.removeProperty(dimension);
    }
    const updated = ['style', 'width', 'height', 'alt', 'title', 'align'].filter(name => image[name] !== null);
    for (const name of updated) {
      if (name === 'style') target.style.cssText += ';' + image.style;
      else target.setAttribute(name, image[name]);
    }
    const visible = renderedImage(target);
    if (visible !== target) {
      const originalSize = visible.getBoundingClientRect();
      const containers = [];
      for (let parent = visible.parentElement; parent; parent = parent.parentElement) {
        containers.push([parent, parent.getBoundingClientRect()]);
      }
      if (target.style.cssText) visible.style.cssText += ';' + target.style.cssText;
      for (const dimension of ['width', 'height']) {
        const value = image[dimension];
        const other = dimension === 'width' ? 'height' : 'width';
        if (/^\d+$/.test(value || '')) visible.style[dimension] = `${value}px`;
        else if (image[other] && !target.style[dimension]) visible.style[dimension] = 'auto';
      }
      const size = visible.getBoundingClientRect();
      for (const [container, box] of containers) {
        // Keep the resize frame aligned with the displayed image in Outlook.
        if (Math.abs(box.width - originalSize.width) < 3) container.style.width = `${size.width}px`;
        if (Math.abs(box.height - originalSize.height) < 3) container.style.height = `${size.height}px`;
      }
    }
    if (updated.length) body.dispatchEvent(new view.InputEvent('input', {bubbles: true, inputType: 'insertReplacementText'}));
    return;
  }

  const template = doc.createElement('template');
  const inert = template.content.ownerDocument;
  function appendExpected(parent, nodes) {
    for (const node of nodes) {
      if (typeof node === 'string') {
        parent.append(inert.createTextNode(node));
        continue;
      }
      const [tag, attributes, children] = node;
      const element = inert.createElement(tag);
      for (const [name, value] of attributes) element.setAttribute(name, value);
      appendExpected(element, children);
      parent.append(element);
    }
  }
  if (expectedNodes) appendExpected(template.content, expectedNodes);
  const imageAttrs = ['src', 'style', 'width', 'height', 'alt', 'title', 'align'];
  function images(container) {
    return [...container.querySelectorAll('img')].map(img => {
      const attributes = Object.fromEntries(imageAttrs.map(name => [name,
        name === 'style' ? img.style.cssText || null : img.getAttribute(name)]));
      if (container === body) {
        const visible = renderedImage(img);
        attributes.resolved = img.src;
        attributes.nativeId = img.id;
        attributes.decoded = img.complete && img.naturalWidth > 0;
        const box = visible.getBoundingClientRect();
        attributes.displayWidth = box.width;
        attributes.displayHeight = box.height;
        attributes.loaded = visible.complete && visible.naturalWidth > 0 && box.width > 0 && box.height > 0 &&
          view.getComputedStyle(visible).visibility === 'visible';
      }
      return attributes;
    });
  }
  if (action === 'images') return images(body);
  if (action === 'expected-images') return images(template.content);

  const blocks = new Set('ADDRESS BLOCKQUOTE CENTER DIV H1 H2 H3 H4 H5 H6 HR LI OL P PRE TABLE TD TH TR UL'.split(' '));
  const semantic = new Set('BLOCKQUOTE CAPTION COL COLGROUP DD DL DT H1 H2 H3 H4 H5 H6 HR LI OL PRE TABLE TD TH TR UL'.split(' '));
  const attributes = ['bgcolor', 'border', 'cellpadding', 'cellspacing', 'colspan', 'dir', 'height', 'rowspan', 'scope', 'span', 'start', 'valign', 'width', 'background'];
  const elementStyles = ('background-color background-image background-position background-repeat background-size border-collapse border-spacing ' +
    'border-top-width border-top-style border-top-color border-right-width border-right-style border-right-color ' +
    'border-bottom-width border-bottom-style border-bottom-color border-left-width border-left-style border-left-color ' +
    'border-radius height width max-width min-width max-height min-height margin-top margin-right margin-bottom margin-left ' +
    'padding-top padding-right padding-bottom padding-left table-layout vertical-align display float').split(' ');
  const textStyles = ('color font-family font-weight font-size font-style font-variant line-height letter-spacing word-spacing ' +
    'text-decoration-line text-decoration-color text-decoration-style text-indent text-transform text-align direction ' +
    'white-space list-style-type list-style-position').split(' ');
  const legacySizes = ['10px', '13px', '16px', '18px', '24px', '32px', '48px'];
  const colorStyle = doc.createElement('canvas').getContext('2d');
  const normalizeColor = value => {
    if (!view.CSS.supports('color', value) || value.toLowerCase() === 'currentcolor') return value;
    colorStyle.fillStyle = value;
    return colorStyle.fillStyle;
  };

  function normalizedStyle(name, value) {
    if (name === 'font-family') return value.toLowerCase().replace(/["']/g, '').replace(/\s*,\s*/g, ',');
    if (name === 'font-weight') return ({700: 'bold', 400: 'normal'})[value] || value;
    if (name.endsWith('color')) return normalizeColor(value);
    return value.replace(/(-?[\d.]+)pt\b/g, (_, number) => `${Math.round(Number(number) * 400 / 3) / 100}px`);
  }

  function styles(element, names) {
    const result = {};
    for (const name of names) {
      const value = element.style.getPropertyValue(name);
      if (value) result[name] = normalizedStyle(name, value);
    }
    return result;
  }

  function describe(tree) {
    const tokens = [];
    const decorations = [];
    const links = [];
    let words = '';
    let pendingBreak = false;

    function addText(data, properties) {
      const value = data.replace(/[\t\r\n\f \u00a0]+/g, ' ');
      for (const chunk of value.match(/\S+| +/g) || []) {
        if (chunk === ' ') { pendingBreak = true; continue; }
        if (pendingBreak && words) words += ' ';
        pendingBreak = false;
        const offset = words.length;
        words += chunk;
        tokens.push({offset, end: words.length, properties});
      }
    }

    function visit(node, parentProperties) {
      if (node.nodeType === view.Node.TEXT_NODE) {
        addText(node.data, parentProperties);
        return;
      }
      if (node.nodeType !== view.Node.ELEMENT_NODE) return;
      const tag = node.tagName;
      const block = blocks.has(tag);
      if (block || tag === 'BR') pendingBreak = true;
      const inherited = {...parentProperties};
      const overrides = {};
      if (tag === 'B' || tag === 'STRONG') overrides['font-weight'] = 'bold';
      if (tag === 'EM' || tag === 'I') overrides['font-style'] = 'italic';
      if (tag === 'U') overrides['text-decoration-line'] = 'underline';
      if (['S', 'STRIKE', 'DEL'].includes(tag)) overrides['text-decoration-line'] = 'line-through';
      if (tag === 'SUB' || tag === 'SUP') inherited.script = tag;
      if (tag === 'FONT') {
        if (node.face) overrides['font-family'] = normalizedStyle('font-family', node.face);
        if (node.color) overrides.color = normalizeColor(node.color);
        if (node.size && legacySizes[Number(node.size) - 1]) overrides['font-size'] = legacySizes[Number(node.size) - 1];
      }
      if (tag === 'CENTER') overrides['text-align'] = 'center';
      if (node.getAttribute('align') && tag !== 'IMG') overrides['text-align'] = node.getAttribute('align').toLowerCase();
      Object.assign(overrides, styles(node, textStyles));
      if (inherited['text-decoration-line'] && overrides['text-decoration-line'] && overrides['text-decoration-line'] !== 'none') {
        overrides['text-decoration-line'] = [...new Set((inherited['text-decoration-line'] + ' ' + overrides['text-decoration-line']).split(' '))].sort().join(' ');
      }
      Object.assign(inherited, overrides);

      const layout = styles(node, elementStyles);
      if (node.getAttribute('bgcolor')) layout['background-color'] ||= normalizeColor(node.getAttribute('bgcolor'));
      if (node.getAttribute('dir') && node.getAttribute('dir') !== 'ltr') inherited.direction = node.getAttribute('dir');
      const highlight = layout['background-color'];
      if (highlight && !block && tag !== 'IMG') {
        inherited['background-color'] = highlight;
        delete layout['background-color'];
      }
      if (['DIV', 'P', 'SPAN'].includes(tag) && Object.keys(layout).length === 1 && layout.display === 'inline') delete layout.display;
      const attrs = Object.fromEntries(attributes.filter(name => !['bgcolor', 'dir'].includes(name) && node.hasAttribute(name))
        .map(name => [name, node.getAttribute(name)]));
      if (tag === 'A' && node.getAttribute('href')) links.push([node.getAttribute('href'), node.textContent.trim()]);
      if (tag === 'IMG') {
        addText('\uFFFC', inherited);
      } else if (semantic.has(tag) || Object.keys(layout).length || Object.keys(attrs).length) {
        decorations.push({tag: semantic.has(tag) ? tag : '', layout, attrs});
      }
      for (const child of node.childNodes) visit(child, inherited);
      if (block || tag === 'IMG') pendingBreak = true;
    }
    for (const node of tree.childNodes) visit(node, {});
    return {words, tokens, decorations, links, images: images(tree)};
  }

  const expected = describe(template.content);
  const actual = describe(body);
  function subset(wanted, found) {
    return Object.entries(wanted).every(([name, value]) => found[name] === value);
  }
  function matchingTextStyles() {
    let index = 0;
    for (const run of expected.tokens) {
      if (!Object.keys(run.properties).length) continue;
      while (index < actual.tokens.length && actual.tokens[index].end <= run.offset) index++;
      for (let compare = index; compare < actual.tokens.length && actual.tokens[compare].offset < run.end; compare++) {
        if (!subset(run.properties, actual.tokens[compare].properties)) return false;
      }
    }
    return true;
  }
  function linksMatch() {
    const canonical = address => {
      try { return new view.URL(address).href; } catch { return address; }
    };
    return expected.links.length === actual.links.length && expected.links.every(([href, label], link) =>
      canonical(href) === canonical(actual.links[link][0]) && label === actual.links[link][1]);
  }
  function layoutMatches() {
    return expected.decorations.length === actual.decorations.length && expected.decorations.every((item, index) => {
      const other = actual.decorations[index];
      return item.tag === other.tag && subset(item.layout, other.layout) && subset(item.attrs, other.attrs);
    });
  }
  const problems = [];
  if (expected.words !== actual.words) problems.push('text or image position');
  if (!matchingTextStyles()) problems.push('font, color, or text styling');
  if (!linksMatch()) problems.push('links');
  if (!layoutMatches()) problems.push('table, list, background, or layout');
  const stableImages = actual.images.map(({loaded, decoded, displayWidth, displayHeight, ...image}) => image);
  return {problems, images: actual.images, expectedImages: expected.images,
    fingerprint: JSON.stringify([body.innerText, actual.tokens, actual.decorations, actual.links, stableImages])};
}
