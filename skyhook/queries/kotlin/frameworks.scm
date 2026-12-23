; Dagger/Hilt: `@Binds fun bind(impl: Room): Repository` and `@Provides fun make(): Repository = Room()`.
((function_declaration (modifiers (annotation (user_type (identifier) @_a))) (function_value_parameters (parameter (user_type) @impl)) (user_type) @bound) @binds (#eq? @_a "Binds"))
((function_declaration (modifiers (annotation (user_type (identifier) @_a))) (user_type) @bound (function_body (call_expression (identifier) @impl))) @binds (#eq? @_a "Provides"))
((function_declaration (modifiers (annotation (user_type (identifier) @_a))) (user_type) @bound (function_body (block (return_expression (call_expression (identifier) @impl))))) @binds (#eq? @_a "Provides"))
; `@Provides fun make(impl: Room): Repository = impl`
((function_declaration (modifiers (annotation (user_type (identifier) @_a))) (function_value_parameters (parameter (identifier) @_p (user_type) @impl)) (user_type) @bound (function_body (identifier) @_r)) @binds (#eq? @_a "Provides") (#eq? @_p @_r))
; Spring: `@EventListener fun on(event: Placed)` listens for a Placed that `publishEvent(Placed(id))` publishes.
((function_declaration (modifiers (annotation [(user_type (identifier) @_a) (constructor_invocation (user_type (identifier) @_a))])) (function_value_parameters . (parameter (user_type) @listens))) (#any-of? @_a "EventListener" "TransactionalEventListener"))
; `@EventListener(Placed::class) fun on()` names its event; `publishEvent(event)` and `publishEvent(shop.Placed(id))` publish one.
((function_declaration (modifiers (annotation (constructor_invocation (user_type (identifier) @_a) (value_arguments . (value_argument (navigation_expression . (_) @listens (identifier) @_class .))))))) (#any-of? @_a "EventListener" "TransactionalEventListener") (#eq? @_class "class"))
((call_expression (navigation_expression (identifier) @_m) (value_arguments . (value_argument [(identifier) (call_expression)] @published))) (#eq? @_m "publishEvent"))
((call_expression (identifier) @_m (value_arguments . (value_argument [(identifier) (call_expression)] @published))) (#eq? @_m "publishEvent"))
