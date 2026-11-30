"! Model provider of ZAGENT_DATA_SRV (SEGW project ZAGENT_DATA, empty data
"! model): the entity types come from the allow-list at run time, built by
"! ZCL_AGENT_DATA_MODEL.
CLASS zcl_zagent_data_mpc_ext DEFINITION
  PUBLIC
  INHERITING FROM zcl_zagent_data_mpc
  CREATE PUBLIC.

  PUBLIC SECTION.
    METHODS define REDEFINITION.
    METHODS get_last_modified REDEFINITION.
  PROTECTED SECTION.
  PRIVATE SECTION.
ENDCLASS.



CLASS zcl_zagent_data_mpc_ext IMPLEMENTATION.

  METHOD define.
    super->define( ).
    NEW zcl_agent_data_model( model )->define( ).
  ENDMETHOD.

  METHOD get_last_modified.
    rv_last_modified = zcl_agent_data_model=>last_modified( super->get_last_modified( ) ).
  ENDMETHOD.
ENDCLASS.
