import 'monaco-editor/editor/contrib/find/browser/findController.js';
import * as monaco from 'monaco-editor/editor/editor.api.js';
import './style.css';

self.MonacoEnvironment = {
  getWorkerUrl: () => '/build/editor.worker.bundle.js',
};

const systemVerilogKeywords = [
  'always', 'always_comb', 'always_ff', 'always_latch', 'and', 'assign', 'automatic', 'begin',
  'buf', 'case', 'casex', 'casez', 'checker', 'class', 'clocking', 'const', 'constraint',
  'covergroup', 'default', 'design', 'disable', 'else', 'end', 'endcase', 'endclass',
  'endfunction', 'endgenerate', 'endinterface', 'endmodule', 'endpackage', 'endprogram',
  'endproperty', 'endtask', 'enum', 'event', 'for', 'force', 'foreach', 'forever', 'fork',
  'function', 'generate', 'genvar', 'if', 'iff', 'import', 'inout', 'input', 'inside',
  'integer', 'interface', 'join', 'localparam', 'logic', 'longint', 'macromodule', 'module',
  'negedge', 'nettype', 'new', 'or', 'output', 'package', 'parameter', 'posedge',
  'program', 'property', 'reg', 'release', 'repeat', 'return', 'signed', 'specify', 'static',
  'string', 'struct', 'task', 'time', 'tri', 'typedef', 'union', 'unique', 'unsigned', 'var',
  'wire', 'while', 'always', 'bit', 'byte', 'char', 'do', 'endproperty', 'endsequence',
  'modport', 'shortint', 'shortreal', 'sequence', 'super', 'this', 'void', 'wait',
];

monaco.languages.register({ id: 'systemverilog' });
monaco.languages.setMonarchTokensProvider('systemverilog', {
  defaultToken: '',
  tokenPostfix: '.sv',
  keywords: systemVerilogKeywords,
  tokenizer: {
    root: [
      [/\/\/.*$/, 'comment'],
      [/\/\*/, 'comment', '@comment'],
      [/[a-zA-Z_$][\w$]*/, { cases: { '@keywords': 'keyword', '@default': 'identifier' } }],
      [/[0-9]+'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+/, 'number'],
      [/\d+(\.\d+)?([eE][+-]?\d+)?/, 'number'],
      [/"([^"\\]|\\.)*$/, 'string.invalid'],
      [/"/, { token: 'string.quote', next: '@string' }],
      [/[{}()[\]]/, '@brackets'],
      [/[=><!~?:&|+\-*\/%^]+/, 'operator'],
      [/[;,.]/, 'delimiter'],
    ],
    comment: [[/[^*]+/, 'comment'], [/\*\//, 'comment', '@pop'], [/\*/, 'comment']],
    string: [[/[^\\"]+/, 'string'], [/\\./, 'string.escape'], [/"/, 'string.quote', '@pop']],
  },
});

monaco.languages.register({ id: 'tcl' });
monaco.languages.setMonarchTokensProvider('tcl', {
  defaultToken: '',
  tokenPostfix: '.tcl',
  keywords: [
    'create_clock', 'create_generated_clock', 'set_clock_uncertainty', 'set_clock_latency',
    'set_input_delay', 'set_output_delay', 'set_input_transition', 'set_load', 'set_false_path',
    'set_multicycle_path', 'set_max_delay', 'set_min_delay', 'get_clocks', 'get_ports',
    'get_pins', 'get_cells', 'get_nets', 'current_design', 'source', 'proc', 'foreach',
    'if', 'else', 'return', 'set', 'puts', 'namespace', 'define_corners', 'read_liberty',
  ],
  tokenizer: {
    root: [
      [/#.*$/, 'comment'],
      [/\$[a-zA-Z_][\w:]*/, 'variable'],
      [/[a-zA-Z_][\w:.-]*/, { cases: { '@keywords': 'keyword', '@default': 'identifier' } }],
      [/\d+(\.\d+)?([eE][+-]?\d+)?/, 'number'],
      [/"([^"\\]|\\.)*$/, 'string.invalid'],
      [/"/, { token: 'string.quote', next: '@string' }],
      [/[{}()[\]]/, '@brackets'],
      [/[=><!~?:&|+\-*\/%^]/, 'operator'],
      [/[;,.]/, 'delimiter'],
    ],
    string: [[/[^\\"]+/, 'string'], [/\\./, 'string.escape'], [/"/, 'string.quote', '@pop']],
  },
});

const params = new URLSearchParams(window.location.search);
const filePath = params.get('file') || '';
const token = new URLSearchParams(window.location.hash.slice(1)).get('token') || '';
const fileName = document.getElementById('file-name');
const pathLabel = document.getElementById('file-path');
const stateLabel = document.getElementById('save-state');
const saveButton = document.getElementById('save-button');
const reloadButton = document.getElementById('reload-button');
const languageLabel = document.getElementById('language-label');

let editor = null;
let revision = '';
let originalValue = '';
let fileBom = false;
let lineEnding = '\n';
let isDirty = false;

const languageByExtension = {
  '.sv': 'systemverilog', '.svh': 'systemverilog', '.v': 'systemverilog', '.vh': 'systemverilog',
  '.sdc': 'tcl', '.tcl': 'tcl',
};

function setState(text, kind) {
  stateLabel.textContent = text;
  stateLabel.dataset.kind = kind;
}

function apiUrl() {
  return `/api/file?path=${encodeURIComponent(filePath)}`;
}

async function readFile() {
  const response = await fetch(apiUrl(), { headers: { Authorization: `Bearer ${token}` } });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Could not open file (${response.status}).`);
  return data;
}

function updateDirtyState() {
  isDirty = Boolean(editor && editor.getValue() !== originalValue);
  saveButton.disabled = !editor || !isDirty;
  setState(isDirty ? 'Unsaved changes' : 'Saved', isDirty ? 'dirty' : 'saved');
}

async function loadFile() {
  setState('Loading file…', 'loading');
  const file = await readFile();
  fileName.textContent = file.name;
  pathLabel.textContent = file.path;
  document.title = `${file.name} — GLI-Flow Code Editor`;
  const extension = `.${file.name.split('.').pop().toLowerCase()}`;
  const language = languageByExtension[extension] || 'plaintext';
  languageLabel.textContent = language === 'systemverilog' ? 'SystemVerilog' : language.toUpperCase();
  revision = file.revision;
  originalValue = file.content;
  fileBom = file.bom;
  lineEnding = file.newline;
  if (!editor) {
    editor = monaco.editor.create(document.getElementById('editor'), {
      value: file.content,
      language,
      theme: 'vs-dark',
      automaticLayout: true,
      fontFamily: 'Cascadia Code, Consolas, monospace',
      fontSize: 13,
      lineHeight: 20,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      renderWhitespace: 'selection',
      smoothScrolling: true,
      wordWrap: 'off',
      padding: { top: 12, bottom: 12 },
    });
    editor.onDidChangeModelContent(updateDirtyState);
    editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, saveFile);
  } else {
    editor.setValue(file.content);
    monaco.editor.setModelLanguage(editor.getModel(), language);
  }
  updateDirtyState();
  editor.focus();
}

async function saveFile() {
  if (!editor || !isDirty) return;
  saveButton.disabled = true;
  setState('Saving…', 'loading');
  try {
    const response = await fetch(apiUrl(), {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        content: editor.getValue(),
        revision,
        bom: fileBom,
        newline: lineEnding,
      }),
    });
    const data = await response.json();
    if (response.status === 409) {
      setState('File changed on disk; reload before saving', 'conflict');
      saveButton.disabled = false;
      return;
    }
    if (!response.ok) throw new Error(data.error || `Save failed (${response.status}).`);
    revision = data.revision;
    originalValue = editor.getValue();
    updateDirtyState();
  } catch (error) {
    setState(error.message || 'Save failed', 'error');
    saveButton.disabled = false;
  }
}

saveButton.addEventListener('click', saveFile);
reloadButton.addEventListener('click', async () => {
  if (isDirty && !window.confirm('Discard unsaved changes and reload the file from disk?')) return;
  try {
    await loadFile();
  } catch (error) {
    setState(error.message || 'Reload failed', 'error');
  }
});
window.addEventListener('beforeunload', (event) => {
  if (isDirty) {
    event.preventDefault();
    event.returnValue = '';
  }
});

if (!filePath || !token) {
  setState('Invalid editor session', 'error');
} else {
  loadFile().catch((error) => setState(error.message || 'Could not open file', 'error'));
}
