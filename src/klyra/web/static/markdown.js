// ── Markdown, Asset URL Normalization & Image Lightbox Module ─────

function resolveAssetUrl(rawUrl, baseUrl = '') {
    if (!rawUrl) return rawUrl;
    let url = rawUrl.trim();
    if (/^(https?:|data:|blob:)/i.test(url)) return url;

    let subject = '';
    const baseMatch = (baseUrl || '').match(/^\/files\/([^/]+)\//);
    if (baseMatch) {
        subject = baseMatch[1];
    }

    // 1. 'docs/<subject>/.assets/...' or 'docs/<subject>/assets/...'
    const docsMatch = url.match(/^\/?docs\/([^/]+)\/\.?assets\/(.+)$/);
    if (docsMatch) {
        return `/files/${docsMatch[1]}/.assets/${docsMatch[2]}`;
    }

    // 2. '/files/<subject>/assets/...' (missing dot on .assets)
    const filesAssetsMatch = url.match(/^\/files\/([^/]+)\/assets\/(.+)$/);
    if (filesAssetsMatch) {
        return `/files/${filesAssetsMatch[1]}/.assets/${filesAssetsMatch[2]}`;
    }

    // 3. Relative '../.assets/...', './.assets/...', '.assets/...', or '../assets/...'
    const relAssetsMatch = url.match(/^(?:\.\.\/|\.\/)*\.?assets\/(.+)$/);
    if (relAssetsMatch) {
        if (subject) {
            return `/files/${subject}/.assets/${relAssetsMatch[1]}`;
        }
        return `/.assets/${relAssetsMatch[1]}`;
    }

    // 4. '<subject>/.assets/...' without leading '/files/'
    const subjAssetsMatch = url.match(/^([a-zA-Z0-9_-]+)\/\.assets\/(.+)$/);
    if (subjAssetsMatch) {
        return `/files/${subjAssetsMatch[1]}/.assets/${subjAssetsMatch[2]}`;
    }

    return url;
}

function normalizeMarkdownImages(text, baseUrl = '') {
    if (!text) return '';
    let inferredBase = baseUrl;
    if (!inferredBase) {
        const subjMatch = text.match(/\/files\/([a-zA-Z0-9_-]+)\/|docs\/([a-zA-Z0-9_-]+)\//);
        if (subjMatch) {
            const s = subjMatch[1] || subjMatch[2];
            inferredBase = `/files/${s}/`;
        }
    }

    // 1. Rewrite ![alt](url) image paths
    let out = text.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, (match, alt, rawUrl) => {
        const resolved = resolveAssetUrl(rawUrl, inferredBase);
        return `![${alt}](${resolved})`;
    });

    // 2. Convert non-image markdown links [label](url.png) that point to image files into inline images
    out = out.replace(/(?<!!)\[([^\]]+)\]\(([^)]+\.(?:png|jpg|jpeg|gif|svg|webp)(?:\?[^)]*)?)\)/gi, (match, label, rawUrl) => {
        const resolved = resolveAssetUrl(rawUrl, inferredBase);
        return `![${label}](${resolved})`;
    });

    // 3. Rewrite markdown links pointing to docs/<subject>/... into /api/download/<subject>/...
    out = out.replace(/(?<!!)\[([^\]]+)\]\(\/?docs\/([a-zA-Z0-9_-]+)\/([^)]+)\)/g, (match, label, subj, rest) => {
        return `[${label}](/api/download/${subj}/${rest})`;
    });

    // 3b. Rewrite markdown links pointing to /files/<subject>/.../<name>.zip into /api/download/<subject>/<name>
    out = out.replace(/(?<!!)\[([^\]]+)\]\(\/files\/([a-zA-Z0-9_-]+)\/(?:[^)]*\/)?([a-zA-Z0-9_-]+)\.zip\)/gi, (match, label, subj, pkg) => {
        return `[${label}](/api/download/${subj}/${pkg})`;
    });

    // 4. Strip hardcoded http(s)://<host>/ prefix on /api/download/... links inside markdown [label](...)
    out = out.replace(/(?<!!)\[([^\]]+)\]\(https?:\/\/[^/)]+(\/api\/download\/[^)]+)\)/gi, (match, label, dlPath) => {
        return `[${label}](${dlPath})`;
    });

    // 5. Convert bare http(s)://.../api/download/<subject>/<rest> or bare /api/download/<subject>/<rest> into clickable download links
    out = out.replace(/(?<![(\["'])(?:https?:\/\/[^\s/)]+)?(\/api\/download\/([a-zA-Z0-9_-]+)\/([a-zA-Z0-9_./-]+))/g, (match, dlPath, subj, rest) => {
        const cleanRest = rest.replace(/[.,;:]+$/, '');
        const cleanPath = `/api/download/${subj}/${cleanRest}`;
        const pkgName = cleanRest.split('/').pop().replace(/\.zip$/i, '');
        return `[📦 Download ${pkgName}.zip](${cleanPath})`;
    });

    return out;
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
}

const _ALLOWED_MD_ELEMENTS = [
    'p', 'br', 'hr',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'strong', 'b', 'em', 'i', 'u', 's', 'del',
    'code', 'pre', 'blockquote',
    'ul', 'ol', 'li',
    'table', 'thead', 'tbody', 'tr', 'th', 'td',
    'a', 'img', 'span', 'div', 'sup', 'sub',
    'details', 'summary', 'kbd', 'mark',
];

const _ALLOWED_MD_ATTRS = [
    'href', 'src', 'alt', 'title', 'class',
    'align', 'colspan', 'rowspan', 'target', 'rel',
    'loading', 'width', 'height',
];

const _ALLOWED_TAG_SET = new Set(_ALLOWED_MD_ELEMENTS);
const _ALLOWED_ATTR_SET = new Set(_ALLOWED_MD_ATTRS);

function _isSafeUrl(rawUrl, isImage = false) {
    if (!rawUrl) return false;
    const trimmed = String(rawUrl).trim();
    if (!trimmed) return false;
    // Strip ASCII control chars and whitespace before scheme inspection
    const normalized = trimmed.replace(/[\u0000-\u0020]+/g, '').toLowerCase();
    if (
        normalized.startsWith('javascript:') ||
        normalized.startsWith('vbscript:') ||
        normalized.startsWith('file:')
    ) {
        return false;
    }
    if (normalized.startsWith('data:')) {
        if (!isImage) return false;
        return /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$/i.test(trimmed);
    }
    return true;
}

function _sanitizeDomRoot(rootNode) {
    const walk = (parent) => {
        const children = Array.from(parent.childNodes);
        for (const node of children) {
            if (node.nodeType === Node.ELEMENT_NODE) {
                const tag = node.tagName.toLowerCase();
                if (!_ALLOWED_TAG_SET.has(tag)) {
                    // Match native Sanitizer API: remove disallowed elements together with their content
                    node.remove();
                    continue;
                }
                for (const attr of Array.from(node.attributes)) {
                    const name = attr.name.toLowerCase();
                    if (name.startsWith('on') || !_ALLOWED_ATTR_SET.has(name)) {
                        node.removeAttribute(attr.name);
                        continue;
                    }
                    if (name === 'href') {
                        if (!_isSafeUrl(attr.value, false)) {
                            node.removeAttribute(attr.name);
                        }
                    } else if (name === 'src') {
                        if (!_isSafeUrl(attr.value, tag === 'img')) {
                            node.removeAttribute(attr.name);
                        }
                    }
                }
                if (tag === 'a' && node.getAttribute('target') === '_blank') {
                    node.setAttribute('rel', 'noopener noreferrer');
                }
                walk(node);
            } else if (node.nodeType !== Node.TEXT_NODE) {
                node.remove();
            }
        }
    };
    walk(rootNode);
}

function sanitizeHtml(dirtyHtml) {
    if (!dirtyHtml) return '';
    if (typeof window !== 'undefined' && window.DOMPurify && typeof window.DOMPurify.sanitize === 'function') {
        return window.DOMPurify.sanitize(String(dirtyHtml), {
            ALLOWED_TAGS: [..._ALLOWED_MD_ELEMENTS, '#text'],
            ALLOWED_ATTR: _ALLOWED_MD_ATTRS,
            ALLOW_ARIA_ATTR: false,
            ALLOW_DATA_ATTR: false,
            KEEP_CONTENT: false,
        });
    }
    const parser = new DOMParser();
    const doc = parser.parseFromString(String(dirtyHtml), 'text/html');
    _sanitizeDomRoot(doc.body);
    return doc.body.innerHTML;
}

function safeSetHTML(el, dirtyHtml) {
    if (!el) return;
    const html = dirtyHtml == null ? '' : String(dirtyHtml);
    if ('setHTML' in Element.prototype) {
        el.setHTML(html, {
            sanitizer: {
                elements: _ALLOWED_MD_ELEMENTS,
                attributes: _ALLOWED_MD_ATTRS,
            },
        });
        return;
    }
    if (typeof window !== 'undefined' && window.DOMPurify && typeof window.DOMPurify.sanitize === 'function') {
        el.innerHTML = window.DOMPurify.sanitize(html, {
            ALLOWED_TAGS: [..._ALLOWED_MD_ELEMENTS, '#text'],
            ALLOWED_ATTR: _ALLOWED_MD_ATTRS,
            ALLOW_ARIA_ATTR: false,
            ALLOW_DATA_ATTR: false,
            KEEP_CONTENT: false,
        });
        return;
    }
    const parser = new DOMParser();
    const doc = parser.parseFromString(html, 'text/html');
    _sanitizeDomRoot(doc.body);
    el.replaceChildren(...doc.body.childNodes);
}

function _preprocessAcademicMarkdown(text) {
    if (!text) return '';
    // Split out fenced code blocks so we never alter code inside ```...```
    const fenceRe = /(```[\s\S]*?```)/g;
    const segments = String(text).split(fenceRe);

    const bareLatexCmdRe = /\\(?:pi|sigma|bowtie|leftouterjoin|rightouterjoin|fullouterjoin|rho|cup|cap|div|land|lor|neg|exists|forall|in|notin|subseteq|subset|mid|rightarrow|leftarrow|leftrightarrow|le|ge|neq|approx|times|cdot|sum|prod|frac|sqrt|text|mathcal|mathbf|lceil|rceil|lfloor|rfloor|infty|alpha|beta|gamma|delta|theta|lambda|mu|omega)\b/;

    for (let s = 0; s < segments.length; s += 2) {
        const lines = segments[s].split('\n');
        const outLines = [];
        for (let i = 0; i < lines.length; i++) {
            let line = lines[i];
            const trimmed = line.trim();

            // 1. Detect option lines like "(a) ..." or "**(a)** ..." or "A. ..."
            const optMatch = line.match(/^(\s*)(?:\*\*)?(\([a-fA-F]\)|[A-F]\.)(?:\*\*)?\s+(.*)$/);
            if (optMatch) {
                const [, indent, label, bodyRaw] = optMatch;
                let body = bodyRaw;
                // Wrap bare LaTeX expressions in option bodies that lack $...$ or \(...\)
                if (
                    body
                    && !body.includes('$')
                    && !body.includes('\\(')
                    && !body.includes('\\[')
                    && !body.includes('`')
                    && bareLatexCmdRe.test(body)
                ) {
                    body = `$${body.trim()}$`;
                }
                // Ensure a blank line before each option so marked never merges (a)(b)(c)(d) onto one line
                if (outLines.length > 0 && outLines[outLines.length - 1].trim() !== '') {
                    outLines.push('');
                }
                outLines.push(`${indent}**${label}** ${body}`);
                continue;
            }

            // 2. Wrap standalone bare LaTeX equation lines (no $, no `, starts with \ or \{)
            if (
                trimmed
                && !trimmed.includes('$')
                && !trimmed.includes('\\(')
                && !trimmed.includes('\\[')
                && !trimmed.includes('`')
                && !trimmed.startsWith('#')
                && !trimmed.startsWith('|')
                && /^(?:\\\{|\\[a-zA-Z]+)/.test(trimmed)
                && bareLatexCmdRe.test(trimmed)
            ) {
                outLines.push(`$$${trimmed}$$`);
                continue;
            }

            outLines.push(line);
        }
        segments[s] = outLines.join('\n');
    }
    return segments.join('');
}

function _protectMathForMarked(mdText) {
    // Extract math expressions outside code blocks/inline code so marked.js
    // never mangles underscores (_) or backslashes (\\) inside LaTeX formulas.
    const mathTokens = [];
    const codeTokens = [];

    let out = String(mdText);

    // 1. Temporarily protect fenced code blocks & inline code
    out = out.replace(/```[\s\S]*?```|`[^`\n]+`/g, (m) => {
        const idx = codeTokens.length;
        codeTokens.push(m);
        return `@@KLYRACODE${idx}@@`;
    });

    // 2. Extract display math ($$...$$, \[...\]) and inline math (\(...\), $...$)
    const mathRe = /(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)(?:\\.|[^$\\\n])+(?<!\s)\$)/g;
    out = out.replace(mathRe, (m) => {
        const idx = mathTokens.length;
        mathTokens.push(m);
        return `@@KLYRAMATH${idx}@@`;
    });

    // 3. Restore code tokens so marked renders code blocks normally
    out = out.replace(/@@KLYRACODE(\d+)@@/g, (_, idx) => codeTokens[Number(idx)] || '');

    return { text: out, mathTokens };
}

function _restoreProtectedMath(html, mathTokens) {
    if (!mathTokens || mathTokens.length === 0) return html;
    return String(html).replace(/@@KLYRAMATH(\d+)@@/g, (_, idx) => {
        const raw = mathTokens[Number(idx)] || '';
        // HTML-escape <, >, & inside LaTeX math (e.g. B < 20) so DOM/sanitizer doesn't treat < as a tag
        return raw
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    });
}

function _parseMarkdownSafe(text, baseUrl = '') {
    const normalized = normalizeMarkdownImages(text, baseUrl);
    const preprocessed = _preprocessAcademicMarkdown(normalized);
    const { text: protectedMd, mathTokens } = _protectMathForMarked(preprocessed);
    const parsedHtml = marked.parse(protectedMd, { gfm: true, breaks: true });
    return _restoreProtectedMath(parsedHtml, mathTokens);
}

function renderMarkdown(text, baseUrl = '') {
    if (!text) return '';
    try {
        return sanitizeHtml(_parseMarkdownSafe(text, baseUrl));
    } catch (e) {
        console.error("Markdown parsing failed:", e);
        return escapeHtml(text);
    }
}

function safeSetMarkdown(el, text, baseUrl = '') {
    if (!el) return;
    if (!text) {
        el.textContent = '';
        return;
    }
    try {
        const parsedHtml = _parseMarkdownSafe(text, baseUrl);
        safeSetHTML(el, parsedHtml);
    } catch (e) {
        console.error("Markdown parsing failed:", e);
        el.textContent = String(text);
    }
}

function openImageLightbox(src, altText = '') {
    let overlay = document.getElementById('imageLightboxOverlay');
    if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'imageLightboxOverlay';
        overlay.className = 'image-lightbox-overlay';
        overlay.innerHTML = `
            <div class="image-lightbox-content">
                <button class="image-lightbox-close" title="Close (Esc)">✕</button>
                <img class="image-lightbox-img" src="" alt="" />
                <div class="image-lightbox-caption"></div>
            </div>
        `;
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay || e.target.classList.contains('image-lightbox-close')) {
                overlay.style.display = 'none';
            }
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && overlay.style.display === 'flex') {
                overlay.style.display = 'none';
            }
        });
        document.body.appendChild(overlay);
    }
    const img = overlay.querySelector('.image-lightbox-img');
    const cap = overlay.querySelector('.image-lightbox-caption');
    img.src = src;
    img.alt = altText || '';
    cap.textContent = altText || '';
    overlay.style.display = 'flex';
}

