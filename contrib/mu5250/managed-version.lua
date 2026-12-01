-- Read only this standalone application's deployment receipt, never factory UCI.
local raw = require("nixio.fs").readfile("/data/openclash/installed-update.json")
if not raw then return nil end
local ok, receipt = pcall(require("luci.jsonc").parse, raw)
if not ok or type(receipt) ~= "table" then return nil end
local version = receipt.plugin_version
if type(version) == "string" and version:match("^%d+%.%d+%.%d+$") then
    return version
end
return nil
