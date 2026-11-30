"! Data provider of ZAGENT_DATA_SRV (SEGW project ZAGENT_DATA): every request
"! is answered by ZCL_AGENT_DATA_PROVIDER (allow-list, authority, one log row).
CLASS zcl_zagent_data_dpc_ext DEFINITION
  PUBLIC
  INHERITING FROM zcl_zagent_data_dpc
  CREATE PUBLIC.

  PUBLIC SECTION.
    METHODS /iwbep/if_mgw_appl_srv_runtime~get_entityset REDEFINITION.
    METHODS /iwbep/if_mgw_appl_srv_runtime~get_entity REDEFINITION.
    METHODS /iwbep/if_mgw_appl_srv_runtime~execute_action REDEFINITION.
  PROTECTED SECTION.
  PRIVATE SECTION.
ENDCLASS.



CLASS zcl_zagent_data_dpc_ext IMPLEMENTATION.

  METHOD /iwbep/if_mgw_appl_srv_runtime~get_entityset.
    NEW zcl_agent_data_provider( )->read_set(
      EXPORTING iv_entity_set_name      = iv_entity_set_name
                io_tech_request_context = io_tech_request_context
      IMPORTING er_entityset            = er_entityset
                es_response_context     = es_response_context ).
  ENDMETHOD.

  METHOD /iwbep/if_mgw_appl_srv_runtime~get_entity.
    NEW zcl_agent_data_provider( )->read_entity(
      EXPORTING iv_entity_set_name      = iv_entity_set_name
                io_tech_request_context = io_tech_request_context
      IMPORTING er_entity               = er_entity ).
  ENDMETHOD.

  METHOD /iwbep/if_mgw_appl_srv_runtime~execute_action.
    NEW zcl_agent_data_provider( )->call_function(
      EXPORTING iv_action_name = iv_action_name
                it_parameter   = it_parameter
      IMPORTING er_data        = er_data ).
  ENDMETHOD.
ENDCLASS.
