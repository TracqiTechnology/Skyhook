(navigation_expression target: (self_expression) @qualifier suffix: (navigation_suffix suffix: (simple_identifier) @name))
; `Theme.gap`: a name written as a type's
(navigation_expression target: (simple_identifier) @qualifier suffix: (navigation_suffix suffix: (simple_identifier) @name))
; `self.car.make`, `car!.make`: a property of a variable whose type the file says
(navigation_expression target: (navigation_expression target: (self_expression) suffix: (navigation_suffix suffix: (simple_identifier))) @qualifier suffix: (navigation_suffix suffix: (simple_identifier) @name))
(navigation_expression target: (postfix_expression (simple_identifier) (bang)) @qualifier suffix: (navigation_suffix suffix: (simple_identifier) @name))
