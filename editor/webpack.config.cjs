const path = require('path');

module.exports = {
  mode: 'production',
  context: __dirname,
  entry: {
    app: './src/index.js',
    'editor.worker': 'monaco-editor/editor/editor.worker.js',
  },
  output: {
    globalObject: 'self',
    filename: '[name].bundle.js',
    path: path.resolve(__dirname, 'build'),
    publicPath: '/build/',
    clean: true,
  },
  module: {
    rules: [
      { test: /\.css$/, use: ['style-loader', 'css-loader'] },
      { test: /\.ttf$/, type: 'asset/resource', generator: { filename: 'fonts/[name][ext]' } },
    ],
  },
  // Monaco's large ESM graph makes the default parallel Terser step use a lot
  // of memory on Windows. Keep the local runtime build responsive and easier
  // to regenerate; source maps are omitted from the shipped assets.
  optimization: { minimize: false },
};
