; Messages a process is sent, which a GenServer's handle_call/handle_cast/handle_info clause takes:
; `GenServer.call(__MODULE__, {:list, x})`, `send(self(), :tick)`, `Process.send_after(self(), :tick, 10)`.
((call target: (dot left: (alias) @_m right: (identifier) @how) (arguments . (_) @target . (_) @message)) (#eq? @_m "GenServer") (#any-of? @how "call" "cast"))
((call target: (identifier) @how (arguments . (_) @target . (_) @message .)) (#eq? @how "send"))
((call target: (dot left: (alias) @_m right: (identifier) @how) (arguments . (_) @target . (_) @message)) (#eq? @_m "Process") (#eq? @how "send_after"))
; Piped: `server |> GenServer.call({:append, x})`, `pid |> send(:tick)`.
((binary_operator left: (_) @target operator: "|>" right: (call target: (dot left: (alias) @_m right: (identifier) @how) (arguments . (_) @message))) (#eq? @_m "GenServer") (#any-of? @how "call" "cast"))
((binary_operator left: (_) @target operator: "|>" right: (call target: (identifier) @how (arguments . (_) @message .))) (#eq? @how "send"))
((binary_operator left: (_) @target operator: "|>" right: (call target: (dot left: (alias) @_m right: (identifier) @how) (arguments . (_) @message))) (#eq? @_m "Process") (#eq? @how "send_after"))
