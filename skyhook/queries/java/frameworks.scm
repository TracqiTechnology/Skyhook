; Dagger: `@Binds abstract Repository bind(Room impl)`, `@Provides Repository make() { return new Room(); }`.
((method_declaration (modifiers (marker_annotation name: (identifier) @_a)) type: (_) @bound parameters: (formal_parameters (formal_parameter type: (_) @impl))) @binds (#eq? @_a "Binds"))
((method_declaration (modifiers (marker_annotation name: (identifier) @_a)) type: (_) @bound body: (block (return_statement (object_creation_expression type: (_) @impl)))) @binds (#eq? @_a "Provides"))
; Spring: `@EventListener void on(Placed event)` and `publishEvent(new Placed(id))`.
((method_declaration (modifiers [(marker_annotation name: (identifier) @_a) (annotation name: (identifier) @_a)]) parameters: (formal_parameters . (formal_parameter type: (_) @listens))) (#any-of? @_a "EventListener" "TransactionalEventListener"))
((method_invocation name: (identifier) @_m arguments: (argument_list . (object_creation_expression type: (_) @publishes))) (#eq? @_m "publishEvent"))
; `@EventListener(Placed.class) void on()` names its event.
((method_declaration (modifiers (annotation name: (identifier) @_a arguments: (annotation_argument_list . (class_literal (_) @listens))))) (#any-of? @_a "EventListener" "TransactionalEventListener"))
