local function ensure_fga_parser()
  local ok_inspect = pcall(vim.treesitter.language.inspect, "fga")
  if ok_inspect then
    return true
  end

  local plugin_dir = vim.fn.stdpath("data") .. "/fga-nvim"
  local parser_dir = plugin_dir .. "/parser"
  local parser_so = parser_dir .. "/fga.so"

  if vim.fn.filereadable(parser_so) == 0 then
    vim.fn.mkdir(parser_dir, "p")
    local tmp = vim.fn.tempname()
    local clone_out = vim.fn.system({
      "git",
      "clone",
      "--depth",
      "1",
      "https://github.com/matoous/tree-sitter-fga",
      tmp,
    })
    if vim.v.shell_error ~= 0 then
      vim.notify("fga.nvim: failed to clone tree-sitter-fga:\n" .. clone_out, vim.log.levels.ERROR)
      vim.fn.delete(tmp, "rf")
      return false
    end

    local cc = vim.env.CC or "cc"
    local compile_out = vim.fn.system({
      cc,
      "-o",
      parser_so,
      "-shared",
      "-fPIC",
      tmp .. "/src/parser.c",
      "-I" .. tmp .. "/src",
      "-Os",
    })
    vim.fn.delete(tmp, "rf")
    if vim.v.shell_error ~= 0 then
      vim.notify("fga.nvim: failed to compile tree-sitter-fga:\n" .. compile_out, vim.log.levels.ERROR)
      return false
    end
  end

  if not vim.tbl_contains(vim.opt.runtimepath:get(), plugin_dir) then
    vim.opt.runtimepath:append(plugin_dir)
  end
  vim.treesitter.language.register("fga", "fga")
  local ok_add, added = pcall(vim.treesitter.language.add, "fga", { path = parser_so })
  return ok_add and added ~= false
end

local function sanitize_fga_highlights()
  -- matoous/tree-sitter-fga uses nvim-treesitter's `(#is-not? local)` predicate,
  -- which has no handler in Neovim 0.12's built-in vim.treesitter.query engine.
  local highlights_path = vim.fn.stdpath("data") .. "/fga-nvim/queries/fga/highlights.scm"
  if vim.fn.filereadable(highlights_path) == 0 then
    return
  end
  local lines = vim.fn.readfile(highlights_path)
  local content = table.concat(lines, "\n")
  if not content:find("is%-not%?", 1) then
    return
  end
  local cleaned = content:gsub("[ \t]*%(#is%-not%?%s+local%)", "")
  local ok_parse = pcall(vim.treesitter.query.parse, "fga", cleaned)
  if not ok_parse then
    return
  end
  vim.fn.writefile(vim.split(cleaned, "\n", { plain = true }), highlights_path)
  pcall(vim.treesitter.query.set, "fga", "highlights", cleaned)
end

local function configure_fga_buf(buf)
  vim.bo[buf].expandtab = true
  vim.bo[buf].shiftwidth = 2
  vim.bo[buf].tabstop = 2
  vim.bo[buf].softtabstop = 2
  vim.bo[buf].commentstring = "# %s"
  pcall(vim.treesitter.start, buf, "fga")
end

return {
  {
    "hedengran/fga.nvim",
    ft = { "fga" },
    init = function()
      vim.filetype.add({
        extension = {
          fga = "fga",
          openfga = "fga",
        },
      })
    end,
    opts = function()
      local lsp_dir = vim.env.EOS_OPENFGA_LSP_DIR or vim.fn.expand("~/.local/share/eos/openfga-lsp")
      local server_js = lsp_dir .. "/server/out/server.node.js"
      return {
        install_treesitter_grammar = true,
        lsp_cmd = (vim.fn.filereadable(server_js) == 1) and { "node", server_js, "--stdio" } or nil,
      }
    end,
    config = function(_, opts)
      require("fga").setup(opts)
      ensure_fga_parser()
      sanitize_fga_highlights()

      if opts.lsp_cmd and vim.fn.has("nvim-0.11") == 1 then
        vim.lsp.config("openfga", {
          cmd = opts.lsp_cmd,
          filetypes = { "fga" },
          root_markers = { "fga.mod", ".git" },
        })
        vim.lsp.enable("openfga")
      end

      local group = vim.api.nvim_create_augroup("eos_fga", { clear = true })
      vim.api.nvim_create_autocmd("FileType", {
        group = group,
        pattern = "fga",
        callback = function(ev)
          configure_fga_buf(ev.buf)
        end,
      })

      for _, buf in ipairs(vim.api.nvim_list_bufs()) do
        if vim.api.nvim_buf_is_loaded(buf) and vim.bo[buf].filetype == "fga" then
          configure_fga_buf(buf)
        end
      end
    end,
  },
  {
    "stevearc/conform.nvim",
    optional = true,
    opts = function(_, opts)
      local eos_root = vim.env.EOS_ROOT or vim.fn.expand("~/personal/eos")
      local fmt_cmd = eos_root .. "/scripts/eos-fga-fmt"
      opts.formatters_by_ft = opts.formatters_by_ft or {}
      opts.formatters_by_ft.fga = { "eos_fga_fmt" }
      opts.formatters = opts.formatters or {}
      opts.formatters.eos_fga_fmt = {
        command = fmt_cmd,
        stdin = true,
      }
    end,
  },
}
